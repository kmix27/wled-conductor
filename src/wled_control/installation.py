"""Multi-controller installation: one namespace across many WLED devices.

WLED's UI and JSON API are scoped to a single controller. An
`Installation` owns several `Device` instances and merges their named
segments into one flat namespace (`seg_idx`), so a single call can target
segments by name, substring or tag across every controller.

Most methods queue changes and return the installation, so commands
chain; `sync()` pushes them to every controller concurrently. A single
concurrent push keeps motion effects better aligned than WLED's own UDP
sync, which adds latency between nodes.

Example:
    ```python
    # Two controllers, each driving 8 strings of 130 pixels.
    # named_segments is a {layout_name: [entries]} dict, applied with
    # set_layout().
    CFG = {
        "device_1": {"ip": "<device_1_ip>",
            "named_segments": {
                "strings": [
                    ("string_00", Segment(id=0, start=0, stop=130)),
                    ("string_01", Segment(id=1, start=130, stop=260)),
                    # ...
                    ("string_07", Segment(id=7, start=910, stop=1040)),
                ],
            },
        },
        "device_2": {"ip": "<device_2_ip>",
            "named_segments": {
                "strings": [
                    ("string_10", Segment(id=0, start=0, stop=130)),
                    # ...
                    ("string_17", Segment(id=7, start=910, stop=1040)),
                ],
            },
        },
    }

    inst = await Installation.create(CFG)

    # create() never pushes geometry; pick a layout (one POST per controller).
    await inst.set_layout("strings").sync()

    # Chain a command; sync() sends it to both controllers concurrently.
    # Only fields that differ from the current state are sent.
    await inst.seg(fx=102, bri=255).pal(27).sync()

    # Step back through previous states.
    await inst.revert(steps=1)

    # set_layout() is local until sync(), so a layout switch and a look
    # can be pushed together as one command per controller.
    await inst.set_layout("strings").state(ps=21).sync()

    # ctrl_name restricts a switch to one controller.
    await inst.set_layout("layout_a", "device_1") \\
        .set_layout("layout_b", "device_2") \\
        .sync()
    ```
"""

from __future__ import annotations
import asyncio
import random
import re
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Optional

from wled import WLEDConnectionError, WLEDInvalidResponseError

from wled_control._async import gather_await
from wled_control.boundary_finder import BoundaryIndexStore, BusIdentity, DeviceIdentity
from wled_control.preset_sync import SyncedPresetStore
from wled_control.palette_sync import SyncedPaletteStore
from wled_control.device_state import DeviceStateStore
from wled_control.config import InstallationConfig, LayoutEntry
from wled_control.colors import Color
from wled_control.named_colors import Colors
from wled_control.device import Device, _normalize_named_entry
from wled_control.layout_plan import LayoutPlan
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
    """A named collection of `Device` controllers treated as one unit.

    Build one with `Installation.create()` (from a config dict) or
    `Installation.load()` (from a config file). Each connected controller
    is also an attribute named after its config key (`inst.h0`).

    Methods that take segment selectors resolve them across every
    controller: `seg_kwd` (name substring, or a list of them),
    `seg_tags`/`tag_mode` (flat tag match), `where_tags` (a boolean tag
    expression, see `tag_query`) and `exclude_kwd`.
    """

    def __init__(self, **kwargs):
        """Initialize from already-connected devices.

        Prefer `Installation.create()` or `Installation.load()`.

        Args:
            ctrl (required): `{ctrl_name: Device}` for every connected
                controller.
            boundary_store_path (optional): Path for the boundary index
                store. Defaults to `~/.wled_control/boundary_indices.json`.
            synced_preset_store_path (optional): Path for the synced preset
                store. Defaults to `~/.wled_control/synced_presets.json`.
            synced_palette_store_path (optional): Path for the synced
                custom-palette store. Defaults to
                `~/.wled_control/synced_palettes.json`.
            device_state (optional): The shared `DeviceStateStore`.
                Defaults to one at `~/.wled_control/device_state.json`.
            cfg (optional): The `InstallationConfig` this was built from.
                Defaults to an empty config.
        """
        self._ctrl: dict[str, Device] = kwargs["ctrl"]
        self.ctrl: list[Device] = []
        """Connected devices, in config order."""
        self.seg_idx: dict[str, dict] = {}
        """`{segment_name: {"cidx": ctrl_index, "sidx": segment_id}}`.

        The flat name index every selector resolves against; rebuilt after
        layout changes.
        """
        self.seg_tags: dict[str, set[str]] = {}
        """`{segment_name: {tag, ...}}`: declared plus runtime tags."""
        self.tag_idx: dict[str, set[str]] = {}
        """`{tag: {segment_name, ...}}`: the reverse of `seg_tags`."""
        self.failed: dict[str, Exception] = {}
        """`{ctrl_name: exception}` for controllers that were unreachable."""
        self.boundaries = BoundaryIndexStore(kwargs.get("boundary_store_path"))
        """Recorded segment-boundary indices (see `mark_boundary()`)."""
        self.layouts: dict[str, dict[str, list[tuple[str, Segment]]]] = {}
        """`{ctrl_name: {layout_name: [(name, Segment), ...]}}`.

        The layouts `set_layout()` can apply, registered from the config's
        `named_segments` (minus any that exceed the controller's
        `maxseg`).
        """
        self.curr_layout = None
        """The last layout name passed to `set_layout()`, installation-wide."""
        self.identity_by_ctrl: dict[str, DeviceIdentity] = {}
        """`{ctrl_name: DeviceIdentity}` for connected controllers."""
        self.ctrl_by_identity_key: dict[str, str] = {}
        """`{DeviceIdentity.key: ctrl_name}`, the reverse of the above."""
        for k, v in self._ctrl.items():
            self.ctrl.append(v)
            setattr(self, k, v)
            v.ctrl_name = k
            self.identity_by_ctrl[k] = v.device_identity
            self.ctrl_by_identity_key[v.device_identity.key] = k
        self._rebuild_seg_idx()
        self._synced_presets = SyncedPresetStore(kwargs.get("synced_preset_store_path"))
        self._synced_palettes = SyncedPaletteStore(kwargs.get("synced_palette_store_path"))
        self.device_state: DeviceStateStore = kwargs.get("device_state") or DeviceStateStore()
        """Which layout each controller was last pushed (shared with devices).

        Read-only here; `Device.update()` writes it.
        """
        self.cfg: InstallationConfig = kwargs.get("cfg") or InstallationConfig()
        """The installation's config, as authored.

        Includes controllers that failed to connect or are disabled, and
        layouts too big to register. File-backed once `load()` or
        `save_cfg()` has run (`cfg.path`).
        """

    def _available_preset_sync_slots(self, ctrl_names=None) -> set:
        """Return preset ids free on every targeted controller.

        An intersection, not a union, so writing to one of these ids can
        never clobber an existing preset on another controller.

        Args:
            ctrl_names: Controllers to check. Defaults to all connected.

        Returns:
            The free preset ids.
        """
        names = ctrl_names if ctrl_names is not None else list(self._ctrl)
        if not names:
            return set()
        return set.intersection(*(self._ctrl[n]._available_preset_slots for n in names))

    def _rebuild_seg_idx(self) -> None:
        """Rebuild `seg_idx`, `seg_tags` and `tag_idx` from the devices.

        Called at construction and after every `sync()`, so name lookups
        follow layout changes. Tags for names no longer live are dropped
        (so they can't leak onto a segment that later reuses the name),
        and each device's declared `named_tags` are merged in by union,
        so runtime tags on still-live names survive.

        Note:
            Because declared tags are re-merged, a plain `untag()` of a
            declared tag only lasts until the next rebuild. Use
            `untag(..., persist=True)` or edit the config to remove one
            permanently.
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
        synced_palette_store_path: Optional[Path] = None,
        device_state_path: Optional[Path] = None,
    ) -> "Installation":
        """Connect to every enabled controller in a config.

        Nothing is pushed: each controller keeps its live segments until
        `set_layout()`. Each controller's last applied layout is seeded
        from the device-facts store (`active_layout`, source `"stored"`),
        report-only.

        Unreachable controllers (`WLEDConnectionError`, including
        timeouts, or a truncated `/json`) are retried; if still down, the
        installation is built from the rest, a `RuntimeWarning` names each
        failure, and they're collected on `failed`. Any other exception
        propagates, so a real bug isn't mistaken for a flaky device.

        Every layout in `named_segments` is registered on `layouts`,
        except one with more segments than that controller's `maxseg`,
        which is dropped with a `RuntimeWarning` (see
        `_drop_oversized_layouts()`).

        Args:
            ctr_conf: A config dict, e.g. `{"h0": {"ip": ...,
                "named_segments": {"strings": [...]}}, ...}`, or an
                `InstallationConfig`. `named_segments` must be a
                `{layout_name: [entries]}` dict; other per-controller keys
                are ignored but preserved. Kept in full as `cfg`, so
                `save_cfg()` never drops anything authored. Controllers
                with `"enabled": False` are kept but never contacted.
            retries: Extra connection attempts per unreachable controller.
            retry_delay: Seconds between attempts.
            boundary_store_path: Where boundary indices are stored.
                Defaults to `~/.wled_control/boundary_indices.json`.
                Records are keyed by hardware identity, not by path.
            synced_preset_store_path: Where `sync_save()` bookkeeping is
                stored. Defaults to `~/.wled_control/synced_presets.json`.
            synced_palette_store_path: Where `push_palette()` bookkeeping
                is stored. Defaults to
                `~/.wled_control/synced_palettes.json`.
            device_state_path: Where applied layouts are stored. Defaults
                to `~/.wled_control/device_state.json`.

        Returns:
            The installation.

        Raises:
            TypeError: If a controller's `named_segments` is a list (the
                removed list form), before any controller is contacted.
                Wrap it as `{"<name>": [...]}` or convert it with
                `print_cfg_with_rebuilt_tags()`.
        """
        # Validated (list-form named_segments raises) before any controller is contacted.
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
            synced_palette_store_path=synced_palette_store_path,
            device_state=device_state,
            cfg=cfg,
        )
        inst.failed = failed
        for ctr_name, lc in layouts_conf_by_ctrl.items():
            layouts_by_name = {name: [e.as_tuple() for e in entries] for name, entries in lc.items()}
            # Same maxseg filter the layout printers apply, so oversized layouts aren't selectable.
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
        """Connect to an installation described by its config file.

        `create()` with the file's contents, plus the file backing that
        `persist=True` and `save_cfg()` write back to. Nothing is pushed.
        If the file no longer matches a controller's stored applied
        layout (layout renamed, entries edited), `layout_drift()` reports
        it. See `config` for the file format.

        Args:
            name: The installation name; reads
                `~/.wled_control/installations/<name>.json`.
            path: An explicit config file path, instead of `name`.
            directory: The directory to look up `name` in.
            retries (optional): Passed to `create()`. Defaults to 2.
            retry_delay (optional): Passed to `create()`. Defaults to 2.0.
            boundary_store_path (optional): Passed to `create()`.
                Defaults to `~/.wled_control/boundary_indices.json`.
            synced_preset_store_path (optional): Passed to `create()`.
                Defaults to `~/.wled_control/synced_presets.json`.
            synced_palette_store_path (optional): Passed to `create()`.
                Defaults to `~/.wled_control/synced_palettes.json`.
            device_state_path (optional): Passed to `create()`. Defaults
                to `~/.wled_control/device_state.json`.

        Returns:
            The installation, backed by the config file.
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
        """Write the config to a file and back the installation with it.

        Writes `cfg` (the config as authored, not runtime-only tags) and
        uses that file for later `persist=True` edits and
        `Installation.load(name)`. The write is atomic; a replaced version
        goes to `installations/.history/<name>/` (newest 20 kept). To save
        a config without connecting to anything, use
        `InstallationConfig.from_dict(CFG).save(name)`.

        Args:
            name: The installation name. Defaults to the file already
                backing the installation.
            path: An explicit file path, instead of `name`.
            directory: The directory to write `name` into. Defaults to
                `~/.wled_control/installations/`.
            overwrite: Whether to replace a different existing file.

        Returns:
            The path written.

        Raises:
            ConfigChangedOnDisk: If the backing file was edited since it
                was loaded.
            FileExistsError: If the target is a different existing file
                and `overwrite` is false.
        """
        return self.cfg.save(name, path=path, directory=directory, overwrite=overwrite)

    def print_cfg(self, var: str = "CFG") -> str:
        """Print the config as a pasteable Python literal.

        The `create()` dict in `(name, Segment(...), {tags})` style,
        including persisted tag edits. Evaluating it needs `Segment` in
        scope.

        Args:
            var: The variable name to assign in the printed code.

        Returns:
            The printed text.
        """
        text = self.cfg.to_python(var)
        print(text)
        return text

    async def layout_plan(self, ctrl_name: str) -> "LayoutPlan":
        """Start a `LayoutPlan` for one controller.

        See `layout_plan.py` for the authoring model: pick two points in
        the controller's global pixel-index space per named segment,
        spanning or skipping recorded boundaries as the layout demands.
        Fetches buses first if they haven't been already (same as
        `_generate_segment_records()`).

        Args:
            ctrl_name: The controller to build a layout for. Must be
                connected.

        Returns:
            A new, empty plan.
        """
        device = self._ctrl[ctrl_name]
        if device.buses is None:
            await device.fetch_buses()
        return LayoutPlan(self, ctrl_name)

    def _identity_for(self, ctr_name: str) -> DeviceIdentity:
        """Return a connected controller's `DeviceIdentity`."""
        return self._ctrl[ctr_name].device_identity

    async def _bus_identity_for(self, device: Device, global_index: int) -> BusIdentity:
        """Resolve which physical bus a global pixel index lives on.

        Fetches `device.buses` first if needed. Keeps boundary records
        scoped per physical string.

        Args:
            device: The controller.
            global_index: A device-wide pixel index.

        Returns:
            The covering bus's identity.
        """
        if device.buses is None:
            await device.fetch_buses()
        return BusIdentity.from_bus(device.bus_for_index(global_index))

    async def mark_boundary(
        self, ctr_name: str, label: str, index: int, seg_id: int = 0
    ) -> None:
        """Record a found segment-boundary index on a controller.

        Scoped to the physical bus the pixel is on, so the same label on
        different strings (e.g. `"trunk_end"` on strings 1 and 3) is kept
        separately, however the pixel space is currently sliced into
        segments. Persisted immediately.

        Args:
            ctr_name: The controller.
            label: The boundary label, e.g. `"trunk_end"`. Use the
                `<stem>_start`/`<stem>_end` convention so the setup wizard
                can reconstruct regions.
            index: The segment-local pixel index (the space
                `illuminate_index()`, `ruler_sweep()`, `bisect_boundary()`
                and `boundary_slider()` work in).
            seg_id: The segment whose current `start` the local index is
                relative to. Determines the bus and the global index,
                which are stored alongside the local index.
        """
        device = self._ctrl[ctr_name]
        global_index = device.state.seg[seg_id].start + index
        bus = await self._bus_identity_for(device, global_index)
        self.boundaries.mark(self._identity_for(ctr_name), bus, label, index, global_index)
    
    async def mark_uniform_boundary(self, ctr_name:str, label:str,  index:int ) -> None:
        """Record the same boundary label at the same index on every segment.

        Calls `mark_boundary()` once per segment, so it's only correct when
        segments map 1:1 onto physical strings. `mark_bus_bounds()` avoids
        that assumption.

        Args:
            ctr_name: The controller.
            label: The boundary label.
            index: The segment-local pixel index, applied to each segment.
        """
        device = self._ctrl[ctr_name]
        for i in range(device.n_seg):
            await self.mark_boundary(ctr_name, label, index, i )

    async def mark_bus_bounds(
        self, ctr_name: str, start_label: str = "bus_start", end_label: str = "bus_end"
    ) -> None:
        """Mark every physical bus's first and last pixel as boundaries.

        Derived from bus geometry (`Device.buses`, from `/json/cfg`)
        rather than through a segment's `start`, so it doesn't assume
        segments map 1:1 onto strings. Every bus gets exactly two entries.
        These also serve as known-correct reference points next to
        hand-marked boundaries in `get_boundaries_all()`. Fetches
        `device.buses` first if needed.

        Args:
            ctr_name: The controller.
            start_label: Label for each bus's first pixel.
            end_label: Label for each bus's last pixel.

        Raises:
            ValueError: If a bus is missing `start`/`len` data.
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
        """Return the boundaries recorded for the bus a segment lives on.

        The bus is resolved from the segment's current `start`, so this
        works however segments were split or renamed since marking. May
        fetch `device.buses`.

        Args:
            ctr_name: The controller.
            seg_id: A segment on the bus of interest.

        Returns:
            `{label: {"local": index, "global": index}}`.
        """
        device = self._ctrl[ctr_name]
        global_index = device.state.seg[seg_id].start
        bus = await self._bus_identity_for(device, global_index)
        return self.boundaries.get(self._identity_for(ctr_name), bus)

    def get_boundaries_all(self, ctr_name: str) -> dict[str, dict[str, dict]]:
        """Return every recorded boundary on a controller, grouped by bus.

        Unlike `get_boundaries()`, never touches the network.

        Args:
            ctr_name: The controller.

        Returns:
            `{bus_key: {label: {"local": index, "global": index}}}`.
        """
        return self.boundaries.get_all_buses(self._identity_for(ctr_name))

    def _partition_bus_into_regions(
        self,
        bus: "Bus",
        bus_boundaries: dict[str, dict],
        bus_start_label: str,
        bus_end_label: str,
    ) -> list[tuple[str, int, int]]:
        """Reconstruct the named regions that partition one physical bus.

        Every `<stem>_start`/`<stem>_end` marker is combined with two
        sentinels at the bus's own first and last pixel (so this works
        even without `mark_bus_bounds()`) and sorted by index. Consecutive
        markers 1 apart are a seam; further apart, they bound a region
        named after the non-sentinel stem (`"unnamed"` if there is none).

        Args:
            bus: The physical bus.
            bus_boundaries: `{label: {"local": ..., "global": ...}}`
                recorded on this bus.
            bus_start_label: The label treated as the start sentinel.
            bus_end_label: The label treated as the end sentinel.

        Returns:
            `[(region_name, local_start, local_end), ...]` sorted by start,
            both ends inclusive (as boundaries are recorded).

        Warns:
            RuntimeWarning: For labels outside the `_start`/`_end`
                convention (skipped), and for regions whose two sides name
                different stems.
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
        """Reconstruct a controller's named regions from recorded boundaries.

        The setup wizard's core, shared by `_generate_segment_config()`
        and the `"boundary"` basic-layout pattern. Each bus is partitioned
        by `_partition_bus_into_regions()`; a bus with no interior markers
        still gets one whole-bus `"<ctr>_s<i>_unnamed"` segment. Names are
        `"<ctr_name>_s<i>_<region>"`, where `<i>` is the bus's position in
        ascending `start` order (the order strings are configured in
        WLED), not its GPIO pin. Names are unique but share the region
        word, so `seg(seg_kwd="trunk")` works across controllers.
        Produces one non-overlapping partition per bus and never touches a
        live device (beyond fetching buses if needed).

        Args:
            ctr_name: The controller.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            `[(name, seg_id, global_start, global_stop), ...]` in id order.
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

    # The string-index stem, e.g. "s2": literal "s" followed by a digit run.
    # Controller/house stems ("t0", "h1", ...) look the same shape but must
    # not contribute parity -- see _stem_tags().
    _STEM_INDEX_RE = re.compile(r"^s(\d+)$")

    @staticmethod
    def _stem_tags(name: str) -> set[str]:
        """Derive auto-tags from a segment name's underscore-separated stems.

        Every stem becomes a tag (`"t0_s2_upper_branch"` gives `{"t0",
        "s2", "upper", "branch"}`), and the `"s<N>"` string-index stem also
        adds `"even"` or `"odd"` from its digits. Other `<letters><digits>`
        stems (controller/house names like `"t0"`/`"h1"`) become plain
        tags only -- they don't contribute parity, since a controller's own
        trailing digit has nothing to do with any given segment's string
        index and would otherwise mark every segment on that controller
        with the same spurious parity. A pure function of the name.

        Args:
            name: The segment name.

        Returns:
            The derived tags.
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
        """Render one segment record as a pasteable config line.

        Produces `("name", Segment(id=.., start=.., stop=.., rev=False,
        mi=False, bm=0), {tags})`. The tag set is always the name's
        `_stem_tags()` plus any explicit `tags`, so pattern tags like
        `"overlay"` are kept.

        Args:
            name: The segment name.
            seg_id: The segment id.
            start: The global start index.
            stop: The global stop index (exclusive).
            bm: Blend mode. Rendered explicitly by default, since an id
                that carried a non-default `bm` from an overlay layout
                would otherwise keep it. `None` omits the field.
            tags: Extra tags to add to the stem tags.
            rev: Reverse flag; `None` renders as `False`.
            mi: Mirror flag; `None` renders as `False`.
            extra: Other `Segment` fields to render verbatim, in order,
                between `mi` and `bm` (so re-printing a hand-edited entry
                never drops a field).

        Returns:
            The source line.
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
        """Format a controller's generated regions as pasteable config lines.

        Shared by `print_segment_config()` and
        `_generate_installation_config()`, which add the surrounding
        `named_segments`/`CFG` wrapper.

        Args:
            ctr_name: The controller.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            One `_format_segment_record()` line per region.
        """
        records = await self._generate_segment_records(ctr_name, bus_start_label, bus_end_label)
        return [self._format_segment_record(*record) for record in records]

    async def print_segment_config(
        self,
        ctr_name: str,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
        layout_name: str = "boundary",
    ) -> str:
        """Print a controller's boundary-derived layout as pasteable config.

        A `named_segments = {layout_name: [...]}` block with one layout,
        reconstructed from recorded boundaries (see
        `_generate_segment_records()` for the naming scheme). Never
        touches a live device's segments.

        Args:
            ctr_name: The controller.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.
            layout_name: The layout name to print. `"boundary"` matches
                the name `print_basic_layouts()` gives this geometry.

        Returns:
            The printed text.
        """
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
        """Return `_generate_segment_config()` output for every controller.

        Args:
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            `{ctr_name: [line, ...]}`.
        """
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
        """Print a full `CFG` dict built from recorded boundary data.

        One block per controller with `"ip"` and a single-layout
        `"named_segments"` dict, ready to paste and apply with
        `set_layout(layout_name)`.

        Args:
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.
            layout_name: The layout name to print.

        Returns:
            The printed text.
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

    # Fields _format_segment_record() takes positionally; the rest go through `extra`.
    _RECORD_POSITIONAL_FIELDS = ("id", "start", "stop", "rev", "mi", "bm")

    @staticmethod
    def print_cfg_with_rebuilt_tags(cfg: dict, list_layout_name: str = "default") -> str:
        """Reprint a `CFG` dict with every segment's auto-tags rebuilt.

        Offline: no device is contacted and no geometry is re-derived.
        Existing tags are kept and unioned with the name's current
        `_stem_tags()`, so pattern tags like `"primary"`/`"overlay"`
        survive while new auto-tagging rules apply retroactively. Every
        other field an entry carries is printed back as it was, and other
        per-controller keys pass through unchanged. `(name, Segment)`
        pairs are accepted.

        Also the migration path for the removed list form: a list-valued
        `named_segments` is printed as a single layout.

        Args:
            cfg: The config dict, e.g. hand-maintained or evaluated from a
                previous `print_*` run.
            list_layout_name: The layout name for a list-form
                `named_segments`.

        Returns:
            The printed text, always in the `{layout_name: [entries]}`
            form `create()` requires.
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
        """Generate the five basic layout patterns for one controller.

        Derived mechanically from bus geometry and recorded boundaries:

        - `"string"`: one whole-bus segment per bus, ignoring interior
          boundaries.
        - `"boundary"`: `_generate_segment_records()`'s fragmented
          regions, reused directly so it can't drift from the wizard.
        - `"string_overlay"`: per bus, a whole-bus primary plus an
          identical-range overlay.
        - `"boundary_string_overlay"`: the boundary fragments plus one
          whole-bus overlay per string on top of them.
        - `"boundary_overlay"`: every boundary fragment gets its own
          identical-range overlay, named `"<fragment>_overlay"`.

        Primaries are tagged `{"primary"}` with `bm=0` (so a switch never
        inherits a previous overlay's blend mode); overlays are tagged
        `{"overlay"}` with `overlay_bm`. Substring matching means
        `seg_kwd="trunk"` also matches `"..._trunk_overlay"`; add
        `seg_tags=["overlay"]` (or exclude it) to disambiguate. Ids restart
        at 0 per pattern, and each overlay gets the id right after what it
        covers, since ascending id is WLED's bottom-to-top compositing
        order. Counts grow fast (8 buses x 3 regions is 24 segments for
        `"boundary"`, 48 for `"boundary_overlay"`).

        Args:
            ctr_name: The controller.
            overlay_bm: Blend mode for overlay segments.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            `{pattern: [(name, seg_id, start, stop, bm, tags), ...]}` in
            id order. A print-only shape for `_format_segment_record()`,
            not the `(name, Segment)` shape `set_layout()` uses.
        """
        device = self._ctrl[ctr_name]
        if device.buses is None:
            await device.fetch_buses()
        identity = self._identity_for(ctr_name)
        all_boundaries = self.boundaries.get_all_buses(identity)
        sorted_buses = sorted(device.buses, key=lambda b: b.start)

        # "boundary" reuses the tested reconstruction directly.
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
        """Format `_generate_basic_layout_records()` output as config lines.

        Args:
            records_by_layout: `{pattern: [record, ...]}`.

        Returns:
            `{pattern: [line, ...]}`.
        """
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
        """Print a controller's generated basic layouts as pasteable config.

        A `named_segments = {...}` dict with up to five patterns (see
        `_generate_basic_layout_records()`), ready for the config's
        `"named_segments"` key. Patterns exceeding the controller's
        `maxseg` are dropped with a warning (a densely fragmented
        controller often loses `boundary_overlay`); if `maxseg` is
        unknown, nothing is dropped.

        Args:
            ctr_name: The controller.
            overlay_bm: Blend mode for overlay segments. Required, since
                three patterns need one and there's no safe default.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            The printed text.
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
        """Print a full `CFG` dict of every controller's basic layouts.

        Same as `print_basic_layouts()` for each controller, with the
        `maxseg` filter applied per controller. Nothing is applied when
        the result is used with `create()`; call `set_layout(name)`.

        Args:
            overlay_bm: Blend mode for overlay segments.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            The printed text.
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
        """Resolve a controller's segment-count cap.

        The firmware's `info.leds.maxseg` if reported, else the config's
        `"maxseg"` override.

        Args:
            device: The controller.

        Returns:
            The segment cap.

        Raises:
            ValueError: If neither is available, so validation is never
                silently skipped.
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
        """Drop layouts with more entries than the controller's `maxseg`.

        The single filter used by the layout printers and by `create()`.
        Only `len()` of each layout is used, so any entry shape works. If
        `maxseg` is unknown, nothing is dropped: printing often happens
        before a `"maxseg"` override exists, and `create()` re-checks.

        Args:
            device: The controller.
            layouts_by_name: `{layout_name: [entries]}`.

        Returns:
            The layouts that fit.

        Warns:
            RuntimeWarning: Once per dropped layout, with the counts.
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
        """Stage a named layout as the pending segment geometry.

        Local only, like `seg()`/`state()`: the push happens at the next
        `sync()`, merged with anything chained after into one command per
        controller. Segment names (`seg_idx`) switch to the new layout
        immediately, so a `seg(seg_kwd=...)` chained right after resolves
        against it.

        No live read is needed: at push time every id from the layout's
        count up to `maxseg` is deleted (`stop=0`). WLED treats deleting a
        missing id as a no-op and only compacts ids after the whole
        request, so this is safe whatever was live. The trade-off is that
        re-applying an unchanged layout always resends its geometry.

        Layouts are structure only: each segment is sent with its geometry,
        name and structural fields (`rev`/`mi`/`grp`/`spc`/`of`/`bm`, the
        entry's value or WLED's default), and any appearance field on an
        entry is ignored with a `RuntimeWarning`. Ids that already existed
        keep their running effect over their new range. Brand-new ids
        inherit the look of the old segment they cover unless
        `inherit_appearance` is false (see `Device.stage_layout()`).

        Each staged controller records `layout_name` as its
        `Device.active_layout`, which `layout_drift()` compares against. If
        a controller's push fails, only that controller rolls back to its
        pre-call state; the others keep their switch.

        Args:
            layout_name: A layout registered from the config's
                `named_segments`.
            ctrl_name: Stage on this controller only, leaving the others
                untouched (for installations where layouts differ per
                controller). Defaults to every controller that has
                `layout_name` registered, silently skipping the rest.
            inherit_appearance: Whether brand-new segment ids inherit the
                look of the old segment they cover. `False` leaves them on
                WLED's default (solid orange).

        Returns:
            This installation, for chaining.

        Raises:
            KeyError: If `ctrl_name` isn't a controller here.
            ValueError: If `ctrl_name` doesn't have `layout_name`
                registered, if the layout exceeds a controller's `maxseg`,
                or if `maxseg` is unknown.

        Note:
            Call `set_layout()` before appearance calls meant for the new
            layout: segment changes already queued against the old ids are
            discarded when staging replaces them.

        Example:
            ```python
            await inst.set_layout("boundary_string_overlay") \\
                .seg(seg_kwd="overlay", fx=glitter_id) \\
                .seg(seg_kwd="trunk", fx=rainbow_id) \\
                .sync()

            await inst.set_layout("layout_a", "device_1") \\
                .set_layout("layout_b", "device_2") \\
                .sync()
            ```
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
        """Check whether each controller's live segments match its layout.

        Read-only: one concurrent `GET /json` per controller; nothing is
        pushed and the local model (including a staged `set_layout()`) is
        untouched.

        The layout compared against is `layout_name` if given
        (`"explicit"`), else the last applied layout (`"active"` this
        session, `"stored"` from an earlier one), else the registered
        layout whose geometry fits best (`"inferred"`, or `"unmatched"`
        with ranked candidates).

        When the chosen layout is the applied one, two questions are
        answered separately:

        - Device drift: live vs exactly what was pushed
          (`report.segments`/`missing`/`extra`,
          `report.reference == "applied"`).
        - Config edited since applied: pushed vs the current config
          layout (`cfg_changes`/`cfg_added`/`cfg_removed`;
          `layout_in_cfg=False` if it was renamed or removed). Report
          only; nothing is re-applied.

        Otherwise live is compared with the config layout directly
        (`reference == "cfg"`). Each entry is paired with the live segment
        at its id and compared with a structure-only `LAYOUT` diff
        (geometry, structural fields and the name; a device-side rename is
        drift). Live segments past the layout's ids are `extra`. `INFO`
        rows are shown but never break `matches`.

        Args:
            ctrl_name: Report on this controller only. Defaults to all.
            layout_name: Compare against this layout instead of the
                applied or inferred one.

        Returns:
            `{ctrl_name: LayoutDriftReport}`. An unreachable controller
            gets a report with `error` set instead of failing the call.

        Raises:
            KeyError: If `ctrl_name` isn't a controller here.
            ValueError: If `ctrl_name` has no layout named `layout_name`.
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
        """Rank registered layouts by how well they fit live segments.

        Args:
            layouts: `{layout_name: [entries]}`.
            live: The live segments.
            ctx: The device's `DiffContext`.

        Returns:
            `[(layout_name, geometry_mismatches, other_differences), ...]`,
            best first.
        """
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
        """Build one controller's drift report; see `layout_drift()`."""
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
        """Run `layout_drift()` and print one summary per controller.

        Args:
            ctrl_name: Report on this controller only. Defaults to all.
            layout_name: Compare against this layout instead of the
                applied or inferred one.

        Returns:
            The reports, as from `layout_drift()`.
        """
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
        """Light every `step`-th pixel of a segment in turn, to spot landmarks.

        A coarse pass before narrowing down with `bisect_boundary()` or
        `boundary_slider()`. Each previously lit pixel is blacked out
        explicitly, since WLED's per-LED override stays lit until
        overwritten. The segment's exact state is captured first and
        restored afterwards (even if interrupted), and none of the sweep's
        own commands land on `state_history`. Records nothing; call
        `mark_boundary()` once you've spotted a landmark.

        Args:
            ctr_name: The controller.
            seg_id: The segment to sweep.
            start: The first segment-local index.
            stop: The index to stop before. Defaults to the segment length.
            step: Distance between lit pixels.
            color: The color to light pixels with.
            dwell: Seconds to hold each pixel.
            clear_first: Whether to black out the segment before starting.

        Example:
            ```python
            await inst.ruler_sweep("t0", seg_id=0, step=15, dwell=1.5)
            # note where the lit pixel crosses the branch fork, then:
            await inst.mark_boundary("t0", "branch_fork", 47, seg_id=0)
            ```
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
        """Binary-search interactively for a segment boundary.

        Lights the midpoint and asks whether it's at or past the landmark,
        converging in about log2(n) steps on the first pixel past the
        split. Answer `y` if the lit pixel is at or past the landmark, `n`
        if it's before, `q` to abort. Like `ruler_sweep()`, blacks out each
        previous pixel, restores the segment's exact state afterwards, and
        keeps its own commands off `state_history`.

        Args:
            ctr_name: The controller.
            label: If given, the result is recorded with `mark_boundary()`
                under this label. Leave `None` to inspect it first.
            seg_id: The segment to search.
            start: The first segment-local index in the range.
            stop: The index to stop before. Defaults to the segment length.
            color: The color to light pixels with.
            clear_first: Whether to black out the segment before starting.
            ask: The prompt function (tests pass a scripted one).

        Returns:
            The converged index, or `None` if aborted.

        Raises:
            ValueError: If the search range is empty.

        Example:
            ```python
            idx = await inst.bisect_boundary("t0", "branch_fork", seg_id=0)
            ```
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
        """Create a live notebook slider that lights one pixel of a segment.

        For free-form browsing of pixel indices, alongside `ruler_sweep()`
        (coarse scan) and `bisect_boundary()` (structured search). Type a
        label and click "Mark boundary here" to record via
        `mark_boundary()`. Unlike the other two, it doesn't restore the
        segment automatically: click "Restore original" (or call
        `.restore()`) when done. Its commands stay off `state_history`.
        Requires `ipywidgets` (`pip install wled_control[widgets]`).

        Args:
            ctr_name: The controller.
            seg_id: The segment to browse.
            start: The slider's lowest segment-local index.
            stop: The index the slider stops before. Defaults to the
                segment length.
            color: The color to light the pixel with.
            label: The initial boundary label.

        Returns:
            A `BoundarySlider`; display it in a notebook cell.

        Example:
            ```python
            display(inst.boundary_slider("t0", seg_id=0))
            ```
        """
        from .boundary_slider import BoundarySlider

        return BoundarySlider(
            self, ctr_name, seg_id, start=start, stop=stop, color=color, label=label
        )

    async def sync(self):
        """Push every controller's pending diff concurrently.

        Usually the last call in a chain, e.g.
        `await inst.seg(fx=102, bri=255).pal(27).sync()`. Waits for every
        controller to finish (success or failure) before rebuilding
        `seg_idx`, so a controller whose layout push failed and rolled back
        is reflected correctly.

        Returns:
            Each controller's `update()` result, in `ctrl` order.

        Raises:
            WLEDError: The first controller failure, in `ctrl` order, after
                every controller has finished. Further failures are
                reported in a `RuntimeWarning`.
        """
        # return_exceptions=True: rebuild seg_idx only after every rollback has finished.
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
        """Save the current (or about-to-be-current) state as a synced preset.

        Written identically to every targeted controller and recorded in
        the synced-preset store. Pending changes in the chain ride along
        in the same push, except a staged `ps`/`pl` load, which is pushed
        first on its own so the save doesn't race WLED's asynchronous
        preset apply.

        To backfill a newly added controller, rebuild the look targeted at
        it and call `sync_save(name, id=<existing id>, overwrite=True,
        ctrl_names=[<new ctrl>])`; the write joins that id's record.
        `sync_coverage()` shows which controllers are missing which ids.

        Args:
            name: The preset name.
            id: A preset id (1-250), or a `(start, stop)` range to pick
                from (stop exclusive). Defaults to any id in 1-250. Without
                `overwrite`, a specific id must be free everywhere and a
                range picks the lowest id free everywhere.
            overwrite: Allow replacing existing presets. With a range, picks
                the lowest id not yet recorded as synced, so repeated calls
                fill the range forward.
            prepend_layout: Prefix `name` with the current layout, e.g.
                `"strings_overlay:shimmer"`.
            save_brightness: Include brightness (WLED's `ib`).
            save_segment_bounds: Include segment bounds (WLED's `sb`).
            ctrl_names: Controllers to save to. Defaults to all.

        Raises:
            KeyError: If `ctrl_names` includes an unknown controller.
            ValueError: If `ctrl_names` is empty, the id or range is
                invalid, `overwrite` is used without an id, no id is
                available, `prepend_layout` is set without a staged layout,
                or the full name exceeds WLED's 32-byte preset name limit.

        Warns:
            RuntimeWarning: If the id is recorded under a different name on
                controllers this call doesn't target, or a controller's
                stored name doesn't match after saving.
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

        # WLED's savePreset() silently truncates "n" to 32 UTF-8 bytes; refuse instead.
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
        """Report which controllers are missing each synced preset.

        Read-only, no network I/O. Backfill a gap with
        `sync_save(..., id=<id>, overwrite=True, ctrl_names=[...])`.

        Returns:
            `{preset_id: [ctrl_name, ...]}` for every synced id some
            connected controller doesn't have. Fully covered ids are
            omitted.
        """
        gaps = {}
        all_keys = set(self.ctrl_by_identity_key)
        for preset_id in self._synced_presets.all_ids():
            recorded_keys = set(self._synced_presets.devices_for(preset_id))
            missing_keys = all_keys - recorded_keys
            if missing_keys:
                gaps[preset_id] = sorted(self.ctrl_by_identity_key[k] for k in missing_keys)
        return gaps

    def clear_synced_store(self, id_or_range) -> None:
        """Forget synced-preset records, without touching the devices.

        Use before a deliberate redo: after clearing `(20, 30)`, repeated
        `sync_save(id=(20, 30), overwrite=True)` calls fill forward from
        20 again. The presets themselves are only replaced by those later
        `sync_save()` writes.

        Args:
            id_or_range: A preset id, or a `(start, stop)` range (stop
                exclusive).
        """
        ids = [id_or_range] if isinstance(id_or_range, int) else list(range(*id_or_range))
        self._synced_presets.clear(ids)

    async def push_palette(
        self,
        stops: list[list],
        name: str,
        *,
        targets: Optional[list[str]] = None,
        sync_id: Optional[int] = None,
    ) -> dict:
        """Write identical custom-palette gradient data to every target.

        The shared primitive behind `propagate_palette()` and
        `palette_builder()`'s push button: every surviving target ends up
        with byte-identical gradient stops at the same numeric id, mirroring
        `sync_save()`'s role for presets. Unlike presets, each device's
        write is a single atomic file upload to a currently-unoccupied id
        -- there's no existing reference to repoint, so a failure on one
        device never leaves it in a half-migrated state.

        Args:
            stops: Gradient stops, `[[pos, r, g, b], ...]` -- from
                `palette_sync.build_custom_palette_stops()`, or read off an
                existing device's `Palette._raw`.
            name: A human label for the synced-palette store (WLED itself
                doesn't name custom palettes).
            targets: Controllers to write to. Defaults to all.
            sync_id: The custom-palette id to use on every target. Defaults
                to the lowest id simultaneously free everywhere (the
                most-loaded target's own next free slot) -- the id a plain
                `/cpal.htm` upload would get next on that controller.

        Returns:
            `{"sync_id": int, "succeeded": [ctrl_name, ...], "failed":
            {ctrl_name: reason}}`.

        Raises:
            KeyError: If `targets` includes an unknown controller.
            ValueError: If `targets` is empty, targets span different
                custom-palette id layouts (pre-16 vs 16+ firmware), or an
                explicit `sync_id` collides with a built-in/state-defined id
                on some target.
        """
        targets = targets if targets is not None else list(self._ctrl)
        unknown = [n for n in targets if n not in self._ctrl]
        if unknown:
            raise KeyError(
                f"Not a controller in this Installation: {unknown} (have: {list(self._ctrl)})."
            )
        if not targets:
            raise ValueError("targets was given but empty -- nothing to push to.")

        by_base: dict[int, list[str]] = {}
        for n in targets:
            by_base.setdefault(self._ctrl[n].custom_palette_base, []).append(n)
        if len(by_base) > 1:
            raise ValueError(
                f"push_palette(): targets span different custom-palette id layouts "
                f"{by_base} -- a shared sync_id can't mean the same thing on both "
                f"(pre-16 counts down from 255, 16+ from 200). Upgrade every "
                f"controller to the same WLED era first."
            )
        custom_base = next(iter(by_base))

        next_free = {n: custom_base - (self._ctrl[n].info.get("cpalcount") or 0) for n in targets}
        if sync_id is None:
            sync_id = min(next_free.values())
        else:
            max_static = max(self._ctrl[n]._static_count for n in targets)
            if sync_id <= max_static:
                raise ValueError(
                    f"sync_id {sync_id} collides with a built-in/state-defined palette "
                    f"id (every target's static block runs up to {max_static})."
                )

        failed: dict[str, str] = {}
        write_targets = []
        for n in targets:
            device = self._ctrl[n]
            needed = custom_base - sync_id + 1
            if needed > device.custom_palette_max:
                failed[n] = (
                    f"{n} ({device.info.get('arch', '?')}) is full at "
                    f"{device.custom_palette_max}/{device.custom_palette_max} custom "
                    f"palettes -- that's this chip's own ceiling, not a bug here. "
                    f"Free up a slot, or replace this controller."
                )
                continue
            if next_free[n] > sync_id:
                warnings.warn(
                    f"push_palette(): placing id {sync_id} on {n} leaves a "
                    f"{next_free[n] - sync_id}-slot gap below its existing custom "
                    f"palettes -- WLED will backfill it with gray placeholders, "
                    f"consuming {next_free[n] - sync_id} extra of its custom-palette slots.",
                    RuntimeWarning,
                )
            write_targets.append(n)

        succeeded: list[str] = []
        for n in write_targets:
            device = self._ctrl[n]
            try:
                await device.write_custom_palette(sync_id, stops)
                await device.update_palettes()
                succeeded.append(n)
            except Exception as e:
                failed[n] = f"{type(e).__name__}: {e}"

        if succeeded:
            identity_keys = [self.identity_by_ctrl[n].key for n in succeeded]
            self._synced_palettes.mark_synced(sync_id, name, identity_keys)

        print(
            f"Pushed {name!r} to custom palette id {sync_id} on {len(succeeded)} "
            f"controller(s): {succeeded}" + (f"; failed: {failed}" if failed else "")
        )
        return {"sync_id": sync_id, "succeeded": succeeded, "failed": failed}

    async def propagate_palette(
        self,
        source_ctrl: str,
        source_id: int,
        *,
        targets: Optional[list[str]] = None,
        sync_id: Optional[int] = None,
        name: Optional[str] = None,
    ) -> dict:
        """Propagate a custom palette created on one controller to the rest.

        For a palette created by hand in WLED's own `/cpal.htm` UI --
        refreshes `source_ctrl`'s palette cache first (this session has no
        other way to know about a palette created outside it), then pushes
        its exact gradient data via `push_palette()`, landing at
        `source_id` on every target by default -- the whole point of
        "propagate" is that other devices get this exact slot too, not
        some unrelated auto-picked one.

        Args:
            source_ctrl: The controller the palette already exists on.
            source_id: Its custom-palette id there.
            targets: Controllers to propagate to. Defaults to every other
                connected controller.
            sync_id: The shared id to use everywhere. Defaults to
                `source_id` itself; pass a different id only if
                `source_id` is already taken for something else on a
                target.
            name: A label for the synced-palette store. Defaults to the
                source palette's own name (e.g. `custom_2` if it was never
                named -- WLED's custom palettes are unnamed by default).

        Returns:
            `push_palette()`'s result.

        Raises:
            KeyError: If `source_ctrl` or a target is unknown.
            ValueError: If `source_id` isn't a custom palette on
                `source_ctrl`.
        """
        if source_ctrl not in self._ctrl:
            raise KeyError(f"Not a controller in this Installation: {source_ctrl!r}.")
        source = self._ctrl[source_ctrl]
        await source.update_palettes()
        palette = source.palettes._pal.get(source_id)
        if palette is None or palette.ptype != "custom":
            raise ValueError(
                f"{source_ctrl}: id {source_id} isn't a custom palette "
                f"(got {None if palette is None else palette.ptype!r})."
            )
        targets = targets if targets is not None else [n for n in self._ctrl if n != source_ctrl]
        return await self.push_palette(
            palette._raw,
            name or palette.name,
            targets=targets,
            sync_id=sync_id if sync_id is not None else source_id,
        )

    def palette_builder(
        self,
        stops: Optional[list[tuple[int, Colors]]] = None,
        *,
        name: str = "",
        targets: Optional[list[str]] = None,
        sync_id: Optional[int] = None,
    ):
        """Create a live notebook palette editor, this package's `/cpal.htm`.

        A slider per gradient stop paired with a named-color picker (no
        raw RGB entry), with a live preview and a "Push to installation"
        button that writes the result via `push_palette()`. Requires
        `ipywidgets` and `matplotlib` (`pip install wled_control[widgets]`).

        Args:
            stops: Initial `(position, Colors member)` pairs. Defaults to
                a two-stop black-to-white gradient.
            name: Initial name for the synced-palette store.
            targets: Controllers to push to. Defaults to all.
            sync_id: The custom-palette id to push to. Defaults to
                `push_palette()`'s auto-picked id.

        Returns:
            A `PaletteBuilder`; display it in a notebook cell.

        Example:
            ```python
            display(inst.palette_builder())
            ```
        """
        from .palette_builder import PaletteBuilder

        return PaletteBuilder(self, stops, name=name, targets=targets, sync_id=sync_id)

    @gather_await
    async def revert(self, steps: int = 1):
        """Step every controller back through `state_history`, concurrently.

        Args:
            steps: How many entries back to go.

        Returns:
            Each controller's resulting state dict, in `ctrl` order.
        """
        return [c.revert(steps) for c in self.ctrl]

    async def demo_sync(self, seconds: int = 10) -> None:
        """Push queued changes, hold them for a while, then revert.

        The revert runs even if the demo is interrupted (an exception, a
        cancelled task, Ctrl-C in a notebook).

        Args:
            seconds: How long to hold the changes.

        Example:
            ```python
            await inst.seg(seg_kwd="string", bri=200).demo_sync(15)
            ```
        """
        try:
            await self.sync()
            await asyncio.sleep(seconds)
        finally:
            await self.revert()

    def _ctrl_indexed_set(self, seg_names) -> dict[int, list[int]]:
        """Group named segments by controller.

        Args:
            seg_names: Segment names from `seg_idx`.

        Returns:
            `{ctrl_index: [segment_id, ...]}`, indexing into `ctrl`.
        """
        d: dict[int, list[int]] = defaultdict(list)
        for s in seg_names:
            idxs = self.seg_idx[s]
            d[idxs["cidx"]].append(idxs["sidx"])
        return d

    @gather_await
    async def status_update(self):
        """Re-fetch every controller's state, concurrently.

        Discards staged-but-unpushed changes (see `Device.status_update()`).

        Returns:
            Each controller's refreshed state dict, in `ctrl` order.
        """
        return [c.status_update() for c in self.ctrl]

    def bri(self, val: int) -> "Installation":
        """Queue a master brightness change on every controller.

        Args:
            val: Brightness, 0-255.

        Returns:
            This installation, for chaining.
        """
        [c.bri(val) for c in self.ctrl]
        return self

    def _resolve_by_kwd(self, seg_kwd: str) -> dict[int, list[int]]:
        """Resolve a name-substring selector; see `_resolve_selector()`."""
        return self._resolve_selector(seg_kwd=seg_kwd)

    def _resolve_selector(
        self,
        seg_kwd: Optional[str | list[str]] = None,
        seg_tags: Optional[list[str]] = None,
        tag_mode: str = "any",
        where_tags: Optional[str] = None,
        exclude_kwd: Optional[str] = None,
    ) -> dict[int, list[int]]:
        """Resolve segment selectors to segment ids, grouped by controller.

        Every filter narrows the same set of named segments (`seg_idx`),
        combined with AND: `seg_kwd="trunk", seg_tags=["overlay"]` matches
        names containing "trunk" that also carry the "overlay" tag.

        Args:
            seg_kwd: A name substring, or a list matching names containing
                any of them.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` (at least one of `seg_tags`) or `"all"`.
            where_tags: A boolean tag expression, e.g.
                `"(trunk | branch) & even & !overlay"` (see `tag_query`).
                A superset of what `seg_tags`/`tag_mode` can express.
            exclude_kwd: Drop names containing this substring (the name
                analog of `!tag`, which `where_tags` can't express).

        Returns:
            `{ctrl_index: [segment_id, ...]}`.

        Raises:
            ValueError: If `tag_mode` is invalid.
            TagQuerySyntaxError: If `where_tags` doesn't parse.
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
        """Return the segment names the selectors match.

        Takes the same filters as `_resolve_selector()`.

        Returns:
            The matching names.
        """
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
        """Add tags to a named segment.

        Tags are wled_control bookkeeping only; nothing is sent to WLED.

        Args:
            name: A currently live named segment.
            *tags: The tags to add.
            persist: Also write the tags to the config file, on the entry
                named `name` in its controller's active layout only.
                Requires a file-backed installation (`load()`, or
                `save_cfg()` once). All-or-nothing: if the write is
                refused, nothing changes. Otherwise the tags last for this
                session, as long as `name` stays live.

        Returns:
            This installation, for chaining.

        Raises:
            KeyError: If `name` isn't a live named segment.
            ValueError: With `persist`, if the installation isn't
                file-backed or `name` has no entry in the active layout.
            ConfigChangedOnDisk: With `persist`, if the file changed on
                disk since it was loaded.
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
        """Remove tags from a named segment.

        Removing a tag the segment doesn't have is a no-op.

        Args:
            name: A currently live named segment.
            *tags: The tags to remove. Omit to remove every tag.
            persist: Also remove them from the config file's entry in the
                active layout (and the controller's declared tags), so
                they stay gone in later sessions. Same rules as
                `tag(..., persist=True)`. Without it, removing a tag
                declared in the layout only lasts until the next `sync()`
                re-merges declared tags.

        Returns:
            This installation, for chaining.

        Raises:
            KeyError: If `name` isn't a live named segment.
            ValueError: With `persist`, if the installation isn't
                file-backed or `name` has no entry in the active layout.
            ConfigChangedOnDisk: With `persist`, if the file changed on
                disk since it was loaded.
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
        """Add tags to every live named segment a selector matches.

        Takes the same filters as `seg()`, combined with AND. At least one
        is required, so a bare call can't tag everything by accident. No
        match is a silent no-op; check with `names_with_tag()`.

        Args:
            *tags: The tags to add.
            seg_kwd: A name substring, or a list matching any of them.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.
            persist: Write every matched entry to the config file in one
                write, with the same rules as `tag(..., persist=True)`.

        Returns:
            This installation, for chaining.

        Raises:
            ValueError: If no tags or no selector is given, or (with
                `persist`) the write is refused.

        Example:
            ```python
            inst.add_tag_where("canopy", where_tags="branch & (upper | mid)",
                               persist=True)
            ```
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
        """Find the config entries `persist=True` writes to for a segment.

        Args:
            name: A live named segment.

        Returns:
            `(ctrl_name, layout_name, entries)` for entries named `name` in
            its controller's active layout.

        Raises:
            ValueError: If there's no such entry (e.g. the layout was
                registered by hand rather than from the config).
        """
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
        """Apply tag edits to the config entries and write the file once.

        All-or-nothing: refused before anything changes, and entries are
        restored if the write fails. On success the registered layout and
        the device's declared tags follow, so the next rebuild agrees with
        the file. The caller updates `seg_tags`/`tag_idx` afterwards.

        Args:
            edits: `{name: (tags_to_add, tags_to_remove)}`; `None` for
                `tags_to_remove` removes every tag.

        Raises:
            ValueError: If the installation isn't file-backed, or a name
                has no config entry in its active layout.
            ConfigChangedOnDisk: If the file changed on disk since load.
        """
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
        """Return every tag currently on a named segment.

        Args:
            name: The segment name.

        Returns:
            A copy of its tags (empty if none).
        """
        return set(self.seg_tags.get(name, set()))

    def names_with_tag(self, tag: str) -> set[str]:
        """Return every named segment currently carrying a tag.

        Args:
            tag: The tag.

        Returns:
            The segment names (empty if none).
        """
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
        """Queue segment field updates across controllers.

        Selectors combine with AND and match named segments on every
        controller (`seg_kwd="eave"` matches eave segments on all of
        them). With no selector, `seg_id` is passed to each controller.
        Each keyword is a `Segment` field (WLED wire key); keys that aren't
        `Segment` fields are ignored.

        Args:
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` (at least one of `seg_tags`) or `"all"`.
            where_tags: A boolean tag expression, e.g.
                `"(trunk | branch) & !overlay"` (see `tag_query`).
            exclude_kwd: Drop names containing this substring.
            on (optional): Turn the segment on or off. Defaults to
                unchanged.
            bri (optional): Segment brightness, 0-255. Defaults to
                unchanged.
            col (optional): Color slots, e.g. `[[255, 0, 0], [0, 0, 0],
                [0, 0, 0]]`; each slot also accepts a `Color`, a
                `named_colors.Colors` member, or a hex string. Defaults
                to unchanged.
            fx (optional): Effect id. Defaults to unchanged.
            sx (optional): Effect speed, 0-255. Defaults to unchanged.
            ix (optional): Effect intensity, 0-255. Defaults to unchanged.
            pal (optional): Palette id. Defaults to unchanged.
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
            This installation, for chaining.

        Raises:
            ValueError: If `tag_mode` is invalid.
            TagQuerySyntaxError: If `where_tags` doesn't parse.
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
        """Queue top-level state updates on every controller.

        Each keyword is a `State` field (WLED wire key); keys that aren't
        `State` fields are ignored.

        Args:
            on (optional): Turn the light on or off (`"t"` toggles).
                Defaults to unchanged.
            bri (optional): Master brightness, 0-255. Defaults to
                unchanged.
            transition (optional): Crossfade time in 100 ms units.
                Defaults to unchanged.
            tt (optional): Crossfade time for this call only. Defaults to
                unchanged.
            ps (optional): Preset id to load. Defaults to unchanged.
            pl (optional): Playlist id to start. Defaults to unchanged.
            psave (optional): Save the current state to this preset id.
                Defaults to no save; prefer `sync_save()`.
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
            This installation, for chaining.
        """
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
        """Queue an effect change on the selected segments.

        Args:
            eff_id: Effect id. Ids differ across firmware versions, so
                check each controller's `effects` list.
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector, used only when no
                other selector is given. Defaults to all segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.
        """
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
        """Queue a palette change on the selected segments.

        Args:
            val: Palette id.
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector, used only when no
                other selector is given. Defaults to all segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.
        """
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
        """Queue an effect speed change on the selected segments.

        Args:
            val: Effect speed, 0-255.
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector, used only when no
                other selector is given. Defaults to all segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.
        """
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

    def _indexed_color(self, color: Color, color_idx: int) -> "Installation":
        [c._set_indexed_color(color, color_idx) for c in self.ctrl]
        return self

    def primary(self, color: Color) -> "Installation":
        """Queue a primary color (slot 0) for every segment.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).

        Returns:
            This installation, for chaining.
        """
        return self._indexed_color(color, 0)

    def secondary(self, color: Color) -> "Installation":
        """Queue a secondary (background) color (slot 1) for every segment.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).

        Returns:
            This installation, for chaining.
        """
        return self._indexed_color(color, 1)

    def tertiary(self, color: Color) -> "Installation":
        """Queue a tertiary color (slot 2) for every segment.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).

        Returns:
            This installation, for chaining.
        """
        return self._indexed_color(color, 2)

    def offsets(
        self,
        mode: str = "default",
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        """Queue a per-segment offset (`of`) pattern across controllers.

        Selectors work as in `seg()`. Within a controller, matched
        segments are always ordered by segment id, lowest first; across
        controllers, the `"global_*"` modes order by `self.ctrl` index
        then segment id. `"stagger"`/`"reverse_stagger"` restart that
        climb on each controller (e.g. 8 strings per controller); the
        `"global_*"` variants run it once across every matched segment
        (e.g. 16 strings end to end). Each segment's offset is computed
        from its own `stop - start`, so uniform bus lengths aren't
        required.

        Args:
            mode: `"default"` (every matched segment to 0), `"random"`
                (an independent random offset per segment), `"stagger"`
                (offsets climb from 0 as segment id rises, restarting per
                controller), `"reverse_stagger"` (like `"stagger"`, but
                climbing as segment id falls), `"global_stagger"` /
                `"global_reverse_stagger"` (the same climbs, but running
                once across every controller instead of restarting).
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` (at least one of `seg_tags`) or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.

        Raises:
            ValueError: If `mode` isn't recognized, or `tag_mode` is
                invalid.
            TagQuerySyntaxError: If `where_tags` doesn't parse.
        """
        valid_modes = {
            "default",
            "random",
            "stagger",
            "reverse_stagger",
            "global_stagger",
            "global_reverse_stagger",
        }
        if mode not in valid_modes:
            raise ValueError(f"mode must be one of {sorted(valid_modes)}, got {mode!r}")

        if (
            seg_kwd is not None
            or seg_tags is not None
            or where_tags is not None
            or exclude_kwd is not None
        ):
            idx = self._resolve_selector(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
        else:
            idx = {i: c._target_seg(seg_id) for i, c in enumerate(self.ctrl)}
        idx = {cidx: sorted(ids) for cidx, ids in idx.items() if ids}

        if mode == "default":
            for cidx, ids in idx.items():
                self.ctrl[cidx].set_seg_kwargs(ids, of=0)
        elif mode == "random":
            for cidx, ids in idx.items():
                ctrl = self.ctrl[cidx]
                for sid in ids:
                    length = self._seg_length(ctrl.state.seg[sid]) or 1
                    ctrl.set_seg_kwargs(sid, of=random.randint(0, max(length - 1, 0)))
        elif mode in ("stagger", "reverse_stagger"):
            for cidx, ids in idx.items():
                self._apply_stagger([(cidx, sid) for sid in ids], reverse=mode == "reverse_stagger")
        else:
            pairs = [(cidx, sid) for cidx in sorted(idx) for sid in idx[cidx]]
            self._apply_stagger(pairs, reverse=mode == "global_reverse_stagger")
        return self

    def _apply_stagger(self, pairs: list[tuple[int, int]], reverse: bool) -> None:
        """Set a climbing offset across an ordered run of segments.

        Each segment's offset is `position / len(pairs)` of its own
        length, so the climb reaches just under a full lap by the last
        segment. Rounding is resolved with `% length`, matching how
        firmware already normalizes `of` past `len - 1`, rather than
        clamping.

        Args:
            pairs: `(ctrl_index, seg_id)` pairs, in the order the climb
                runs.
            reverse: Count position from the end of `pairs` instead of
                the start.
        """
        n = len(pairs)
        for p, (cidx, sid) in enumerate(pairs):
            position = (n - 1 - p) if reverse else p
            ctrl = self.ctrl[cidx]
            length = self._seg_length(ctrl.state.seg[sid])
            offset = round(position * length / n) % length if length else 0
            ctrl.set_seg_kwargs(sid, of=offset)

    @staticmethod
    def _seg_length(seg: Segment) -> int:
        """Return a segment's pixel count from live geometry.

        Prefers `stop - start` over `.len`: `set_layout()` always keeps
        `start`/`stop` current but never sends `len` (see `Segment.len`),
        so `.len` can be stale on a segment whose geometry just changed.

        Args:
            seg: The segment.

        Returns:
            The segment's length, or 0 if its geometry is unknown.
        """
        if seg.start is not None and seg.stop is not None:
            return seg.stop - seg.start
        return seg.len or 0

    def reverse(self, seg_id=None) -> "Installation":
        """Queue reversing segments on every controller.

        Args:
            seg_id: A per-controller segment selector (see `Device`).
                Defaults to all segments.

        Returns:
            This installation, for chaining.
        """
        [c.reverse(seg_id) for c in self.ctrl]
        return self

    def unreverse(self, seg_id=None) -> "Installation":
        """Queue un-reversing segments on every controller.

        Args:
            seg_id: A per-controller segment selector (see `Device`).
                Defaults to all segments.

        Returns:
            This installation, for chaining.
        """
        [c.unreverse(seg_id) for c in self.ctrl]
        return self

    def mirror(self, seg_id=None) -> "Installation":
        """Queue mirroring segments on every controller.

        Args:
            seg_id: A per-controller segment selector (see `Device`).
                Defaults to all segments.

        Returns:
            This installation, for chaining.
        """
        [c.set_seg_kwargs(seg_id, mi=True) for c in self.ctrl]
        return self

    def unmirror(self, seg_id=None) -> "Installation":
        """Queue un-mirroring segments on every controller.

        Args:
            seg_id: A per-controller segment selector (see `Device`).
                Defaults to all segments.

        Returns:
            This installation, for chaining.
        """
        [c.set_seg_kwargs(seg_id, mi=False) for c in self.ctrl]
        return self

    async def save(self, preset_id: int):
        """Save the current state to a preset on every controller, now.

        Pushes immediately. Prefer `sync_save()`, which checks for free
        ids and records the preset as synced.

        Args:
            preset_id: The preset id, 1-250.
        """
        await self.state(psave=preset_id).sync()

    async def on(self):
        """Turn every controller on, now (pushes immediately)."""
        await self.state(on=True).sync()

    async def off(self):
        """Turn every controller off, now (pushes immediately)."""
        await self.state(on=False).sync()

