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
    # Only the fields you set are sent, not the whole state.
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
import logging
import random
import warnings
import webbrowser
from collections import defaultdict
from pathlib import Path
from typing import Optional, Union

from wled import WLEDConnectionError, WLEDInvalidResponseError

from wled_conductor._async import gather_await
from wled_conductor.boundary_finder import BoundaryIndexStore, BusIdentity, DeviceIdentity
from wled_conductor.preset_sync import SyncedPresetStore
from wled_conductor.palette_defs import BUILTIN_PALETTES, Palettes
from wled_conductor.palette_sync import SyncedPaletteStore
from wled_conductor.palettes import _FALLBACK_KEY, Palette, _palette_fix, _palette_key
from wled_conductor.device_state import DeviceStateStore
from wled_conductor.push_log import PushedController, PushLog, PushRecord, PushRecords
from wled_conductor.recording import Recording, Recordings, installation_folder, list_recordings
from wled_conductor.config import InstallationConfig, LayoutEntry, stem_tags
from wled_conductor.colors import Color
from wled_conductor.named_colors import Colors
from wled_conductor.device import Device
from wled_conductor.effects import Effect
from wled_conductor.effect_defs import Effects
from wled_conductor.layout_plan import LayoutPlan
from wled_conductor.live_stream import LiveFeed, ViewStream
from wled_conductor.live_view import Drawing, Stroke, View, ViewCapture, check_segment_order
from wled_conductor.models import Segment, State
from wled_conductor.runs import Run, runs_for_bus
from wled_conductor.segment_diff import (
    FIELD_RULES,
    STATE_RULES,
    Category,
    DiffKind,
    LayoutDriftReport,
    LayoutDriftReports,
    compare_layout,
    geometry_mismatches,
    layout_entries_changes,
)
from wled_conductor.tag_query import parse_tag_query

logger = logging.getLogger(__name__)


# What replay() queues from a logged state: segment fields that make up a
# look (selection and the UI-only segment set excluded), geometry only when
# no layout is staged, and the global look fields.
_REPLAY_GEOMETRY = tuple(
    k for k, r in FIELD_RULES.items() if r.category is Category.GEOMETRY
) + ("n",)
_REPLAY_SEG_FIELDS = tuple(
    k for k in FIELD_RULES if k not in _REPLAY_GEOMETRY and k not in ("sel", "set")
)
_REPLAY_STATE = tuple(k for k, rules in STATE_RULES.items() if DiffKind.LOOK in rules)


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
                store. Defaults to `~/.wled_conductor/boundary_indices.json`.
            synced_preset_store_path (optional): Path for the synced preset
                store. Defaults to `~/.wled_conductor/synced_presets.json`.
            synced_palette_store_path (optional): Path for the synced
                custom-palette store. Defaults to
                `~/.wled_conductor/synced_palettes.json`.
            synced_palette_store (optional): The `SyncedPaletteStore`
                itself, shared with the devices (`create()` passes it).
                Defaults to one at `synced_palette_store_path`.
            device_state (optional): The shared `DeviceStateStore`.
                Defaults to one at `~/.wled_conductor/device_state.json`.
            cfg (optional): The `InstallationConfig` this was built from.
                Defaults to an empty config.
            push_log_dir (optional): Root directory of the push log.
                Defaults to `~/.wled_conductor/push_log/`.
            recording_dir (optional): Root directory of recordings.
                Defaults to `~/.wled_conductor/recordings/`.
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
        """The installation-wide layout name, or `None` if unknown.

        Set by `set_layout()`, by loading a synced preset, and by
        `create()` when every controller's stored layout is confirmed
        live. `sync_save()` prefixes preset names with it.
        """
        self.identity_by_ctrl: dict[str, DeviceIdentity] = {}
        """`{ctrl_name: DeviceIdentity}` for connected controllers."""
        # The ViewBinder bind_view() made last, closed when it's replaced.
        self._binder = None
        # The ViewServer serve_view() made last, stopped when it's replaced.
        self._server = None
        self.ctrl_by_identity_key: dict[str, str] = {}
        """`{DeviceIdentity.key: ctrl_name}`, the reverse of the above."""
        self.fx: Effects = Effects.lazy(
            lambda: Effects.merge({c.ctrl_name: c.fx for c in self.ctrl})
        )
        """Effect classes for every controller, merged by effect name.

        `inst.fx.Rainbow(speed=40, size=200)` makes an effect value;
        queue it with `eff()` or `seg(fx=...)`, and each matched
        controller resolves it to its own effect id and slots. Offers
        every effect at least one controller reports; each class takes
        every parameter any supported firmware gives the effect. Built on
        first use. `Device.fx` has one
        controller's classes, with ids; see also
        [Effects](../guides/looks.md#effects-and-palettes).
        """
        self.palettes: Palettes = Palettes.merged(
            lambda: {c.ctrl_name: c.palettes for c in self.ctrl}
        )
        """Palettes for every controller, merged by name.

        `inst.palettes.Lava` is a palette value; queue it with `pal()` or
        `seg(pal=...)`, and each matched controller resolves it to its
        own id. Offers every palette at least one controller reports:
        the built-ins, and custom palettes by their synced name (else
        `Custom<slot>`). Stays current as controllers' palettes are
        re-read. `inst.palettes.show()` (or `report()`) lists every
        gradient with each controller's id and name and its sync status.
        `Device.palettes` has one controller's palettes, with ids and
        gradient stops; see also
        [Effects and palettes](../guides/looks.md#effects-and-palettes).
        """
        for k, v in self._ctrl.items():
            self.ctrl.append(v)
            setattr(self, k, v)
            v.ctrl_name = k
            if v.palettes is not None:
                v.palettes.label = k
            self.identity_by_ctrl[k] = v.device_identity
            self.ctrl_by_identity_key[v.device_identity.key] = k
        self._rebuild_seg_idx()
        self._synced_presets = SyncedPresetStore(kwargs.get("synced_preset_store_path"))
        self._synced_palettes: SyncedPaletteStore = kwargs.get(
            "synced_palette_store"
        ) or SyncedPaletteStore(kwargs.get("synced_palette_store_path"))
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
        self._push_log_dir: Optional[Path] = kwargs.get("push_log_dir")
        self._recording_dir: Optional[Path] = kwargs.get("recording_dir")
        # Recordings in progress: each push is told to them.
        self._recorders: set = set()
        # The live feeds, one per controller, shared by every stream,
        # server and recording; closed when the last user releases it.
        self._feeds: dict = {}
        self._feed_users: dict[str, int] = {}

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
        push_log_dir: Optional[Path] = None,
        recording_dir: Optional[Path] = None,
    ) -> "Installation":
        """Connect to every enabled controller in a config.

        Nothing is pushed: each controller keeps its live segments until
        `set_layout()`. Each controller's last applied layout is seeded
        from the device-facts store. If the live segments still have that
        layout's ids, bounds and names, its segment names and tags load
        (source `"verified"`), and `curr_layout` is set when every
        controller agrees; otherwise it's report-only (source
        `"stored"`) and names stay empty until `set_layout()`.

        Unreachable controllers (`WLEDConnectionError`, including
        timeouts, or a truncated `/json`) are retried; if still down, the
        installation is built from the rest, a `RuntimeWarning` names each
        failure, and they're collected on `failed`. Any other exception
        propagates, so a real bug isn't mistaken for a flaky device.

        Every layout in `named_segments` is registered on `layouts`,
        except one with more segments than that controller's `maxseg`,
        which is dropped with a `RuntimeWarning` (see
        `_drop_oversized_layouts()`).

        Use it to build an installation from a dict in code, for experiments or
        tests. For a saved installation, `load()` is the usual entry point.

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
                Defaults to `~/.wled_conductor/boundary_indices.json`.
                Records are keyed by hardware identity, not by path.
            synced_preset_store_path: Where `sync_save()` bookkeeping is
                stored. Defaults to `~/.wled_conductor/synced_presets.json`.
            synced_palette_store_path: Where `push_palette()` bookkeeping
                is stored. Defaults to
                `~/.wled_conductor/synced_palettes.json`.
            device_state_path: Where applied layouts are stored. Defaults
                to `~/.wled_conductor/device_state.json`.
            push_log_dir: Where the push log is kept. Defaults to
                `~/.wled_conductor/push_log/`.
            recording_dir: The recordings root; each installation's
                recordings go in a folder of its own under it by default.
                Defaults to `~/.wled_conductor/recordings/`.

        Returns:
            The installation.

        Raises:
            ConfigError: If the config is malformed, before any
                controller is contacted.

        See Also:
            - [`load()`][load]: the same, from a config file.
            - [`save_cfg()`][save_cfg]: turn a dict-built installation into a
              file.
            - [Getting started](../getting-started.md#2-connect)
        """
        # Validated before any controller is contacted.
        cfg = InstallationConfig.from_dict(ctr_conf)
        enabled = {n: c for n, c in cfg.controllers.items() if c.enabled}

        async def _create_one(ctr_name, cc):
            attempt = 0
            while True:
                try:
                    dev = await Device.create(
                        cc.ip, device_state_store=device_state, synced_palette_store=synced_palettes
                    )
                    dev.maxseg_override = cc.maxseg
                    return ctr_name, dev, cc.layouts
                except (WLEDConnectionError,WLEDInvalidResponseError)  as e:
                    if attempt >= retries:
                        return ctr_name, e, None
                    attempt += 1
                    await asyncio.sleep(retry_delay)

        device_state = DeviceStateStore(device_state_path)
        synced_palettes = SyncedPaletteStore(synced_palette_store_path)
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
            synced_palette_store=synced_palettes,
            device_state=device_state,
            cfg=cfg,
            push_log_dir=push_log_dir,
            recording_dir=recording_dir,
        )
        inst.failed = failed
        for ctr_name, lc in layouts_conf_by_ctrl.items():
            layouts_by_name = {name: [e.as_tuple() for e in entries] for name, entries in lc.items()}
            # Same maxseg filter generate_layouts() applies, so oversized layouts aren't selectable.
            inst.layouts[ctr_name] = inst._drop_oversized_layouts(
                ctrl[ctr_name], layouts_by_name
            )
        inst._verify_stored_layouts()
        return inst

    def _layout_tags(self, ctrl_name: str, layout_name: Optional[str]) -> dict[str, set[str]]:
        """Return `{segment_name: tags}` declared by a registered layout.

        Args:
            ctrl_name: The controller.
            layout_name: The layout; unregistered names have no tags.

        Returns:
            The tags of every entry that declares some.
        """
        return {
            e[0]: set(e[2])
            for e in self.layouts.get(ctrl_name, {}).get(layout_name, [])
            if len(e) > 2
        }

    def _verify_stored_layouts(self) -> None:
        """Load names for each stored layout that's still what's live.

        A controller's stored layout is confirmed when the live segments
        (from `create()`'s fetch) have its ids, bounds and names.
        Structural fields such as offsets may differ: they're part of a
        look, and `layout_drift()` reports them. A confirmed controller
        gets the layout's names and tags (source `"verified"`); the rest
        stay report-only. `curr_layout` is set when every controller is
        confirmed on the same layout.
        """
        verified = []
        for name, device in self._ctrl.items():
            applied = device.applied_layout
            if device.active_layout_source != "stored" or applied is None or applied.layout is None:
                continue
            live = device.state.seg or []
            diffs, missing, extra = compare_layout(
                applied.as_layout_entries(), live, device.diff_context()
            )
            live_names = {s.id: s.n for s in live}
            if geometry_mismatches(diffs, missing, extra) or any(
                live_names.get(e["id"]) != e.get("n") for e in applied.entries
            ):
                continue
            device._load_layout_names(list(applied.entries), self._layout_tags(name, applied.layout))
            device.active_layout_source = "verified"
            verified.append(applied.layout)
        if verified and len(verified) == len(self._ctrl) and len(set(verified)) == 1:
            self.curr_layout = verified[0]
        self._rebuild_seg_idx()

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

        The usual way to start a session.

        Args:
            name: The installation name; reads
                `~/.wled_conductor/installations/<name>.json`.
            path: An explicit config file path, instead of `name`.
            directory: The directory to look up `name` in.
            retries (optional): Passed to `create()`. Defaults to 2.
            retry_delay (optional): Passed to `create()`. Defaults to 2.0.
            boundary_store_path (optional): Passed to `create()`.
                Defaults to `~/.wled_conductor/boundary_indices.json`.
            synced_preset_store_path (optional): Passed to `create()`.
                Defaults to `~/.wled_conductor/synced_presets.json`.
            synced_palette_store_path (optional): Passed to `create()`.
                Defaults to `~/.wled_conductor/synced_palettes.json`.
            device_state_path (optional): Passed to `create()`. Defaults
                to `~/.wled_conductor/device_state.json`.
            push_log_dir (optional): Passed to `create()`. Defaults to
                `~/.wled_conductor/push_log/`.
            recording_dir (optional): Passed to `create()`. Defaults to
                `~/.wled_conductor/recordings/`.

        Returns:
            The installation, backed by the config file.

        See Also:
            - [`create()`][create]: build from a dict instead.
            - [`InstallationConfig`][InstallationConfig]:
              the file format.
            - [Your data on disk](../concepts/data.md#the-installation-config)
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

        Call it after changes that only touch the in-memory config:
        `generate_layouts()`, `LayoutPlan.materialize()` and
        `rebuild_stem_tags()`. Tag edits made with `persist=True` are written
        straight away and don't need it.

        Args:
            name: The installation name. Defaults to the file already
                backing the installation.
            path: An explicit file path, instead of `name`.
            directory: The directory to write `name` into. Defaults to
                `~/.wled_conductor/installations/`.
            overwrite: Whether to replace a different existing file.

        Returns:
            The path written.

        Raises:
            ConfigChangedOnDisk: If the backing file was edited since it
                was loaded.
            FileExistsError: If the target is a different existing file
                and `overwrite` is false.

        See Also:
            - [`InstallationConfig.save()`][InstallationConfig.save]:
              the same without an installation.
            - [Your data on disk](../concepts/data.md#safe-writes)
        """
        return self.cfg.save(name, path=path, directory=directory, overwrite=overwrite)

    def print_cfg(self, var: str = "CFG") -> str:
        """Print the config as a pasteable Python literal.

        The `create()` dict in `(name, Segment(...), {tags})` style,
        including persisted tag edits. Evaluating it needs `Segment` in
        scope.

        Use it to paste a config into a script or notebook as a `create()`
        dict.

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

        Use it when the generated layouts don't fit: one segment across two
        strings, a part split where no boundary was marked, or a subset of
        parts.

        Args:
            ctrl_name: The controller to build a layout for. Must be
                connected.

        Returns:
            A new, empty plan.

        See Also:
            - [`generate_layouts()`][generate_layouts]: the standard patterns.
            - [Author a custom
              layout](../guides/layouts.md#author-a-custom-layout)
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

        Use it when strings differ. When every string on a controller shares
        one pattern, `mark_uniform_boundary()` marks them all at once.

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

        See Also:
            - [`mark_uniform_boundary()`][mark_uniform_boundary]: one index on
              every string.
            - [`mark_bus_bounds()`][mark_bus_bounds]: each string's first and
              last pixel.
            - [`ruler_sweep()`][ruler_sweep],
              [`bisect_boundary()`][bisect_boundary],
              [`boundary_slider()`][boundary_slider]: find the index first.
            - [Layouts and
              boundaries](../concepts/layouts.md#from-boundaries-to-regions)
        """
        device = self._ctrl[ctr_name]
        global_index = device.state.seg[seg_id].start + index
        bus = await self._bus_identity_for(device, global_index)
        self.boundaries.mark(self._identity_for(ctr_name), bus, label, index, global_index)
    
    async def mark_uniform_boundary(self, ctr_name: str, label: str, index: int) -> None:
        """Record the same boundary label at the same index on every bus.

        For controllers whose strings share one physical pattern (e.g. every
        string of a tree runs trunk then branch). `index` is local to each
        bus (its first pixel is 0) and resolved from bus geometry
        (`Device.buses`), not through segments, so the result doesn't
        depend on which layout is applied. Fetches `device.buses` first if
        needed.

        Args:
            ctr_name: The controller.
            label: The boundary label.
            index: The bus-local pixel index, applied to each bus.

        Raises:
            ValueError: If `index` is past the end of any bus, or a bus is
                missing `start`/`len` data. Checked before anything is
                recorded.

        See Also:
            - [`mark_boundary()`][mark_boundary]: one string at a time.
            - [Getting started](../getting-started.md#3-find-the-boundaries)
        """
        device = self._ctrl[ctr_name]
        if device.buses is None:
            await device.fetch_buses()
        for bus in device.buses:
            if bus.start is None or bus.len is None:
                raise ValueError(
                    f"{device!r}: bus {bus.pin!r} is missing start/len data "
                    "from /json/cfg -- can't resolve a bus-local index."
                )
            if not 0 <= index < bus.len:
                raise ValueError(
                    f"{device!r}: index {index} is outside bus {bus.pin!r} "
                    f"(length {bus.len}); nothing was recorded."
                )
        identity = self._identity_for(ctr_name)
        for bus in device.buses:
            self.boundaries.mark(
                identity, BusIdentity.from_bus(bus), label, index, bus.start + index
            )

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

        Run it once per controller before generating layouts, so every region
        has a known start and end.

        Args:
            ctr_name: The controller.
            start_label: Label for each bus's first pixel.
            end_label: Label for each bus's last pixel.

        Raises:
            ValueError: If a bus is missing `start`/`len` data.

        See Also:
            - [`generate_layouts()`][generate_layouts]: turns boundaries into
              layouts.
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

        See Also:
            - [`get_boundaries_all()`][get_boundaries_all]: every string,
              without the network.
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

        Every marker belongs to one side of the cut it makes: a
        `<stem>_start` pixel to the region after it, a `<stem>_end` pixel
        to the region before it. So the regions never overlap, and
        `trunk_end` at 49 on a 100-LED bus gives `trunk` 0-49 and
        `unnamed` 50-99. A region is named by its own markers, the
        `_start` that opens it and the `_end` that closes it; the bus's
        own first and last pixel bound it where no marker does (so this
        works without `mark_bus_bounds()`, whose labels name nothing). A
        `_end` and the `_start` on the next pixel make one seam with no
        region between; two `_start`s or two `_end`s 1 apart make a
        1-LED region. When a name repeats on one bus, later regions get
        `_2`, `_3`, ... in index order.

        Args:
            bus: The physical bus.
            bus_boundaries: `{label: {"local": ..., "global": ...}}`
                recorded on this bus.
            bus_start_label: The label of the bus's first pixel, ignored.
            bus_end_label: The label of the bus's last pixel, ignored.

        Returns:
            `[(region_name, local_start, local_end), ...]` sorted by start,
            both ends inclusive (as boundaries are recorded), covering
            every LED of the bus exactly once.

        Warns:
            RuntimeWarning: For labels outside the `_start`/`_end`
                convention (skipped); for a region between markers that
                both belong to its neighbors (named `"unnamed"`); and for
                a region opened and closed by different stems (named
                `"<a>_to_<b>"`).
        """
        # A cut at p separates LED p-1 from LED p. `opens[p]` holds the
        # `_start` markers at p, `closes[p]` the `_end` markers at p-1.
        opens: dict[int, list[tuple[str, str]]] = defaultdict(list)
        closes: dict[int, list[tuple[str, str]]] = defaultdict(list)
        for label, idx in bus_boundaries.items():
            if label in (bus_start_label, bus_end_label):
                continue  # the bus's own edges always bound it
            local = idx["local"]
            if label.endswith("_start"):
                opens[local].append((label[: -len("_start")], f"{label}@{local}"))
            elif label.endswith("_end"):
                closes[local + 1].append((label[: -len("_end")], f"{label}@{local}"))
            else:
                warnings.warn(
                    f"Boundary label {label!r} doesn't match the "
                    "'<stem>_start'/'<stem>_end' convention -- skipped, "
                    "not used to partition the bus.",
                    RuntimeWarning,
                )

        cuts = sorted({0, bus.len, *opens, *closes})
        regions: list[tuple[str, int, int]] = []
        seen: dict[str, int] = {}
        for lo, hi in zip(cuts, cuts[1:]):
            own = opens.get(lo, []) + closes.get(hi, [])
            stems = list(dict.fromkeys(stem for stem, _ in own))
            if not stems:
                name = "unnamed"
                neighbors = closes.get(lo, []) + opens.get(hi, [])
                if neighbors:
                    warnings.warn(
                        f"LEDs {lo}-{hi - 1} lie next to "
                        f"{' and '.join(m for _, m in neighbors)}, but no "
                        "marker of their own names them (a '_start' names "
                        "the region after it, an '_end' the region before "
                        f"it) -- named 'unnamed'. Mark '<stem>_start' at "
                        f"{lo} or '<stem>_end' at {hi - 1} to name them.",
                        RuntimeWarning,
                    )
            else:
                name = "_to_".join(stems)
                if len(stems) > 1:
                    warnings.warn(
                        f"Ambiguous region {lo}-{hi - 1}: its markers "
                        f"{' and '.join(m for _, m in own)} don't share a "
                        f"stem -- named {name!r}. Consider re-marking with "
                        "a shared stem.",
                        RuntimeWarning,
                    )
            seen[name] = seen.get(name, 0) + 1
            if seen[name] > 1:
                name = f"{name}_{seen[name]}"
            regions.append((name, lo, hi - 1))
        return regions

    async def _generate_segment_records(
        self,
        ctr_name: str,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> list[tuple[str, int, int, int]]:
        """Reconstruct a controller's named regions from recorded boundaries.

        The setup wizard's core: the `"boundary"` pattern of
        `_generate_basic_layout_records()`. Each bus is partitioned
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
            id order; `generate_layouts()` turns each record into a
            `LayoutEntry` with `_record_entry()`.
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

    _LAYOUT_PATTERNS = (
        "string",
        "boundary",
        "string_overlay",
        "boundary_string_overlay",
        "boundary_overlay",
    )

    @staticmethod
    def _record_entry(
        name: str, seg_id: int, start: int, stop: int, bm: int, tags: set[str]
    ) -> LayoutEntry:
        """Turn one `_generate_basic_layout_records()` record into an entry.

        Tagged with the name's `stem_tags()` plus the record's own
        `"primary"`/`"overlay"` tag.
        """
        seg = Segment(id=seg_id, start=start, stop=stop, rev=False, mi=False, bm=bm)
        return LayoutEntry(name, seg, stem_tags(name) | tags)

    async def generate_layouts(
        self,
        ctrl_name: Optional[str] = None,
        *,
        overlay_bm: int,
        patterns: Optional[list[str]] = None,
        overwrite: bool = False,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> "Installation":
        """Generate the basic layouts from recorded boundaries into the config.

        Up to five patterns per controller, derived from bus geometry and
        recorded boundaries (see `_generate_basic_layout_records()`):
        `"string"`, `"boundary"`, `"string_overlay"`,
        `"boundary_string_overlay"` and `"boundary_overlay"`. Each entry is
        tagged with its name's `stem_tags()` plus `"primary"` or
        `"overlay"`. The layouts are written into `cfg` and registered for
        `set_layout()`, like `LayoutPlan.materialize()`. In-memory only:
        call `save_cfg()` to persist. Nothing is pushed to a device.

        A pattern exceeding a controller's `maxseg` is skipped (a densely
        fragmented controller often loses `"boundary_overlay"`); if
        `maxseg` is unknown, nothing is skipped.

        Use it when the standard patterns fit the installation. For segments
        that span or skip boundaries, author a layout with `layout_plan()`.

        Args:
            ctrl_name: Generate for this controller only. Defaults to every
                connected controller.
            overlay_bm: Blend mode for overlay segments. Required, since
                three patterns need one and there's no safe default.
            patterns: The pattern names to generate. Defaults to all five.
            overwrite: Replace layouts that already exist under a pattern's
                name. Without it, an existing name is refused before
                anything is written.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            This installation, for chaining.

        Raises:
            KeyError: If `ctrl_name` isn't a connected controller.
            ValueError: If a pattern name is unknown, a controller has no
                entry in `cfg`, or a layout already exists and `overwrite`
                is false.

        Warns:
            RuntimeWarning: Once per skipped oversized pattern, for
                boundary labels that can't be turned into regions, and for
                regions no marker of their own names (see
                [Layouts and boundaries](../concepts/layouts.md#from-boundaries-to-regions)).

        Example:
            ```python
            await inst.generate_layouts(overlay_bm=10)
            inst.save_cfg()
            await inst.set_layout("boundary").sync()
            ```

        See Also:
            - [`layout_plan()`][layout_plan]: custom spans.
            - [`set_layout()`][set_layout]: apply a layout.
            - [Layouts and boundaries](../concepts/layouts.md)
        """
        if ctrl_name is not None and ctrl_name not in self._ctrl:
            raise KeyError(
                f"{ctrl_name!r} is not a connected controller in this "
                f"Installation (have: {list(self._ctrl)})."
            )
        targets = [ctrl_name] if ctrl_name is not None else list(self._ctrl)
        wanted = list(patterns) if patterns is not None else list(self._LAYOUT_PATTERNS)
        unknown = [p for p in wanted if p not in self._LAYOUT_PATTERNS]
        if unknown:
            raise ValueError(
                f"unknown layout pattern(s) {unknown} (have: {list(self._LAYOUT_PATTERNS)})"
            )
        no_cfg = [n for n in targets if n not in self.cfg.controllers]
        if no_cfg:
            raise ValueError(f"{no_cfg} have no entry in this installation's config")
        if not overwrite:
            clashes = {
                n: sorted(set(wanted) & set(self.cfg.controllers[n].layouts)) for n in targets
            }
            clashes = {n: c for n, c in clashes.items() if c}
            if clashes:
                raise ValueError(
                    f"layouts already exist in the config: {clashes} -- pass "
                    "overwrite=True to replace them"
                )

        # Generate everything before writing anything, so a failure leaves cfg untouched.
        generated: dict[str, dict[str, list[LayoutEntry]]] = {}
        for n in targets:
            records = await self._generate_basic_layout_records(
                n, overlay_bm, bus_start_label, bus_end_label
            )
            records = self._drop_oversized_layouts(
                self._ctrl[n], {p: records[p] for p in wanted}
            )
            generated[n] = {
                p: [self._record_entry(*r) for r in recs] for p, recs in records.items()
            }
        for n, layouts in generated.items():
            self._put_layouts(n, layouts)
        return self

    def _put_layouts(self, ctrl_name: str, layouts: dict[str, list[LayoutEntry]]) -> None:
        """Write layouts into a controller's config and register them.

        Shared by `generate_layouts()` and `LayoutPlan.materialize()`. Each
        layout replaces any of the same name in `cfg`, and is registered on
        `layouts` (for `set_layout()`) only if it fits the controller's
        `maxseg`, as in `create()`. In-memory only.

        Args:
            ctrl_name: The controller.
            layouts: `{layout_name: [entries]}`.

        Raises:
            ValueError: If the controller has no entry in `cfg`.

        Warns:
            RuntimeWarning: Once per layout too big to register.
        """
        cc = self.cfg.controllers.get(ctrl_name)
        if cc is None:
            raise ValueError(f"{ctrl_name!r} has no entry in this installation's config")
        cc.layouts.update({name: list(entries) for name, entries in layouts.items()})
        device = self._ctrl.get(ctrl_name)
        if device is None:
            return
        registered = self.layouts.setdefault(ctrl_name, {})
        for name in layouts:
            registered.pop(name, None)
        registered.update(
            self._drop_oversized_layouts(
                device, {name: [e.as_tuple() for e in entries] for name, entries in layouts.items()}
            )
        )

    def rebuild_stem_tags(self) -> int:
        """Add each config entry's `stem_tags()` to its tags, in place.

        Runs `InstallationConfig.rebuild_stem_tags()` on `cfg`, then
        re-registers layouts and refreshes the live segments' declared
        tags, so the new tags apply this session. Tags are only ever
        added. In-memory only: call `save_cfg()` to persist.

        Use it after renaming segments by hand in the config, so their name-
        derived tags match.

        Returns:
            The number of config entries that gained a tag.

        Example:
            ```python
            inst.rebuild_stem_tags()
            inst.save_cfg()
            ```

        See Also:
            - [`InstallationConfig.rebuild_stem_tags()`][InstallationConfig.rebuild_stem_tags]:
              offline.
        """
        changed = self.cfg.rebuild_stem_tags()
        for ctrl_name, device in self._ctrl.items():
            cc = self.cfg.controllers.get(ctrl_name)
            if cc is None:
                continue
            registered = self.layouts.get(ctrl_name, {})
            for name in registered:
                if name in cc.layouts:
                    registered[name] = [e.as_tuple() for e in cc.layouts[name]]
            for e in cc.layouts.get(device.active_layout, []):
                if e.tags and e.name in device.named_seg_index:
                    device.named_tags[e.name] = device.named_tags.get(e.name, set()) | e.tags
        self._rebuild_seg_idx()
        return changed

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

        The single filter used by `generate_layouts()`, `_put_layouts()` and
        `create()`. Only `len()` of each layout is used, so any entry shape
        works. If `maxseg` is unknown, nothing is dropped: generating often
        happens before a `"maxseg"` override exists, and `set_layout()`
        re-checks.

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

        See Also:
            - [`layout_drift()`][layout_drift]: check a layout is still in
              place.
            - [`generate_layouts()`][generate_layouts],
              [`layout_plan()`][layout_plan]: where layouts come from.
            - [Layouts and
              boundaries](../concepts/layouts.md#switching-layouts)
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
    ) -> LayoutDriftReports:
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

        Use it to find out whether anything outside this session (the WLED app,
        a button, a reboot) changed segment structure. It covers structure
        only; for effects, colors and palettes use `Device.changes_since()`.

        Args:
            ctrl_name: Report on this controller only. Defaults to all.
            layout_name: Compare against this layout instead of the
                applied or inferred one.

        Returns:
            `{ctrl_name: LayoutDriftReport}`, which prints (or displays
            in a notebook) as every report's summary. An unreachable
            controller gets a report with `error` set instead of failing
            the call.

        Raises:
            KeyError: If `ctrl_name` isn't a controller here.
            ValueError: If `ctrl_name` has no layout named `layout_name`.

        See Also:
            - [`Device.changes_since()`][Device.changes_since]:
              every rendered field, one controller.
            - [`LayoutDriftReport`][LayoutDriftReport]:
              the report.
            - [Drift](../concepts/drift.md)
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
        reports = LayoutDriftReports()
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

    async def runs(
        self,
        ctrl_name: Optional[str] = None,
        *,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> list[Run]:
        """List the physical runs recorded boundaries cut each bus into.

        A run is one boundary-to-boundary stretch of one bus, named after
        the labels' stem (see `runs`), e.g. `"t0.pin0.trunk"`. The same
        partition `generate_layouts()` builds its `"boundary"` layout
        from, but independent of any layout. A bus with no interior
        boundaries is one `"unnamed"` run. Fetches buses first if
        needed; never changes a device.

        Args:
            ctrl_name: This controller only. Defaults to every connected
                controller.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.

        Returns:
            The runs, by controller in config order, then by bus start,
            then by index.

        Raises:
            KeyError: If `ctrl_name` isn't a connected controller.

        Warns:
            RuntimeWarning: For boundary labels that can't be turned into
                runs, and for runs no marker of their own names.

        See Also:
            - [`generate_view()`][generate_view]: a view from the runs.
            - [Live view](../guides/live-view.md)
        """
        if ctrl_name is not None and ctrl_name not in self._ctrl:
            raise KeyError(
                f"{ctrl_name!r} is not a connected controller in this "
                f"Installation (have: {list(self._ctrl)})."
            )
        targets = [ctrl_name] if ctrl_name is not None else list(self._ctrl)
        for name in targets:
            if self._ctrl[name].buses is None:
                await self._ctrl[name].fetch_buses()
        return self._runs_now(targets, bus_start_label, bus_end_label)

    def _runs_now(
        self,
        targets: list[str],
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
        *,
        boundaries: Optional[dict[str, dict]] = None,
    ) -> list[Run]:
        """Return `runs()` for controllers whose buses are already fetched.

        Never awaits, so a caller can catch its warnings without the
        catch spanning other tasks' work.

        Args:
            targets: The controllers, in order.
            bus_start_label: The label treated as each bus's start.
            bus_end_label: The label treated as each bus's end.
            boundaries: `{ctrl_name: {bus_key: {label: index}}}` to use
                instead of the recorded boundaries, for those
                controllers.

        Returns:
            The runs, as `runs()` returns them.

        Warns:
            RuntimeWarning: As `runs()` does.
        """
        out: list[Run] = []
        for name in targets:
            device = self._ctrl[name]
            if boundaries is not None and name in boundaries:
                all_boundaries = boundaries[name]
            else:
                all_boundaries = self.boundaries.get_all_buses(self._identity_for(name))
            for bus in sorted(device.buses, key=lambda b: b.start):
                bus_id = BusIdentity.from_bus(bus)
                regions = self._partition_bus_into_regions(
                    bus, all_boundaries.get(bus_id.key, {}), bus_start_label, bus_end_label
                )
                out.extend(runs_for_bus(name, bus_id, bus.start, regions))
        return out

    async def generate_view(
        self, name: str = "columns", *, spacing: float = 8.0, overwrite: bool = False
    ) -> View:
        """Generate a column view of every run into the config.

        Each bus becomes a vertical column split into its runs (see
        `View.columns()`), every connected controller side by side. Use it
        for parallel strings, where columns are the true picture; it
        needs no drawing. In-memory only: call `save_cfg()` to persist.

        Args:
            name: The view's name in `cfg.views`.
            spacing: The distance between columns, in LEDs.
            overwrite: Replace an existing view of that name.

        Returns:
            The view.

        Raises:
            ValueError: If the view exists and `overwrite` is false.

        Example:
            ```python
            await inst.generate_view()
            inst.save_cfg()
            (await inst.capture_view("columns")).plot()
            ```

        See Also:
            - [`capture_view()`][capture_view]: draw it with live colors.
            - [Live view](../guides/live-view.md)
        """
        if name in self.cfg.views and not overwrite:
            raise ValueError(f"view {name!r} already exists in the config -- pass overwrite=True to replace it")
        view = View.columns(await self.runs(), spacing=spacing)
        self.cfg.views[name] = view
        return view

    async def bind_view(
        self,
        name: str,
        drawing: Drawing,
        *,
        ctrl_name: Optional[str] = None,
        overwrite: bool = False,
        chase_hz: float = 12.0,
        idle_stop: float = 300.0,
        widget: bool = False,
        open_browser: bool = True,
    ):
        """Bind a drawing's lines to runs, with each run lit in turn.

        Binds in the browser page `serve_view()` serves: the running
        server's tabs switch to binding, or, with none running, a server
        starts (on this machine only; start one with `serve_view(host=...)`
        first to bind from a phone). It walks every bus from its data-in
        end, chasing a light along each run on the hardware, and you
        click the line that lights up, near the end the chase starts
        from (one click picks the line and the direction). The chase is
        sent over UDP realtime (`Device.send_realtime()`), so segments
        and the running look are untouched and come back by themselves.
        "Save view" writes the view into `cfg.views` and, when the
        config has a file, saves it; "End binding" goes back to watching
        (the saved view, or what the page showed before). A run that
        lights two lines means a boundary between them isn't marked
        yet: "Lights two lines?" splits it (see `ViewBinder.split()`),
        and "Save view" writes the new boundaries with the view.

        With `widget=True` it's a notebook widget instead, a matplotlib
        figure to click (`ipympl`, `%matplotlib widget`) or bind by line
        number. Requires `ipywidgets` and matplotlib
        (`pip install wled_conductor[widgets]`).

        One binder lights the hardware at a time: a new `bind_view()`
        first closes the previous binder (see `ViewBinder.close()`),
        page or widget, so re-running the cell never leaves a controller
        in realtime mode. The chase also stops by itself after
        `idle_stop` seconds with no binding; "Light run" starts it
        again.

        Use it for any installation that isn't parallel strings; for
        those, `generate_view()` needs no drawing.

        Args:
            name: The view's name in `cfg.views`.
            drawing: The lines, e.g. from `Drawing.from_svg()`.
            ctrl_name: Bind this controller's runs only. Defaults to
                every connected controller.
            overwrite: Allow replacing an existing view of that name.
            chase_hz: Chase frames per second.
            idle_stop: Seconds the chase runs with no binding, skip or
                undo before it stops by itself.
            widget: Bind in a notebook widget instead of the page.
            open_browser: Open the page in the default browser when no
                tab has it open.

        Returns:
            The `ViewBinder`; displayed in a notebook cell, it links to
            the page. With `widget=True`, a `BinderWidget` to display.

        Raises:
            ValueError: If the view exists and `overwrite` is false.
            KeyError: If `ctrl_name` isn't a connected controller.

        Example:
            ```python
            from wled_conductor import Drawing

            await inst.bind_view("house", Drawing.from_svg("house.svg"))
            ```

        See Also:
            - [`generate_view()`][generate_view]: no drawing needed.
            - [`serve_view()`][serve_view]: the page it binds in.
            - [Live view](../guides/live-view.md#draw-and-bind-any-other-shape)
        """
        binder = await self._new_binder(
            name, drawing, ctrl_name=ctrl_name, overwrite=overwrite, chase_hz=chase_hz, idle_stop=idle_stop
        )
        if widget:
            from .view_binder import BinderWidget

            return BinderWidget(binder)
        server = self._server if self._server is not None and self._server.running else None
        try:
            if server is None:
                server = await self._start_server()
            await server._bind(binder)
        except BaseException:
            await binder.close("the page couldn't start")
            if self._binder is binder:
                self._binder = None
            raise
        if open_browser and not server.tabs:
            await asyncio.to_thread(webbrowser.open, server.url)
        return binder

    async def edit_view(
        self,
        name: Optional[str] = None,
        *,
        new: bool = False,
        overwrite: bool = False,
        open_browser: bool = True,
    ):
        """Edit a view's strokes in the browser page, or draw a new one there.

        Every tab of the page `serve_view()` serves switches to editing
        (with none running, a server starts on this machine). Drag a
        line's end to move it, drag the line to move it whole, draw new
        lines, delete or reverse one, and pick the run a line binds; ends
        snap to other lines' ends. A line can also be left with no run
        and bound later on lit hardware ("Bind unbound lines", as
        `bind_view()` binds). "Save view" writes the view into
        `cfg.views` and, when the config has a file, saves it; "Close"
        goes back to watching (what isn't saved is dropped). The page's
        "Edit view" button does the same for the view it shows.

        Use it to fix a view after binding, or to draw an installation
        without another drawing tool; for an SVG you've drawn already,
        use `bind_view()`.

        Args:
            name: The view's name in `cfg.views`. Defaults to the view
                the page shows.
            new: Start from an empty view of that name, to draw one.
            overwrite: With `new`, allow a name that's already a view;
                saving replaces it.
            open_browser: Open the page in the default browser when no
                tab has it open.

        Returns:
            The running `ViewServer`; its `url` is the page.

        Raises:
            KeyError: If there's no such view (or none to default to)
                and `new` is false.
            ValueError: If `new`, the view exists and `overwrite` is
                false.
            RuntimeError: If the page is binding, recording or editing
                another view.

        Example:
            ```python
            await inst.edit_view("street")        # fix a view's strokes
            await inst.edit_view("house", new=True)  # draw one from nothing
            ```

        See Also:
            - [`bind_view()`][bind_view]: bind a drawing made elsewhere.
            - [`serve_view()`][serve_view]: the page it edits in.
            - [Live view](../guides/live-view.md#edit-a-view-in-the-page)
        """
        server = self._server if self._server is not None and self._server.running else None
        if server is None:
            server = await self._start_server()
        if name is None:
            name = server._edit_name if server.editor is not None else server.name
            if not name:
                raise KeyError("no view to edit -- name one, or draw one with new=True")
        await server._edit(name, new=new, overwrite=overwrite)
        if open_browser and not server.tabs:
            await asyncio.to_thread(webbrowser.open, server.url)
        return server

    async def _start_server(self):
        """Start a server for the page, on this machine only.

        It shows the first view in the config, or nothing when there is
        none (a binding then fills it).

        Returns:
            The running `ViewServer`, kept as `_server`.
        """
        from .view_server import ViewServer

        if self.cfg.views:
            return await self.serve_view(open_browser=False)
        server = ViewServer(self, "", View([]), {}, [], recordings_root=self._recordings_folder())
        await server.start()
        self._server = server
        return server

    async def _new_binder(
        self,
        name: str,
        drawing: Drawing,
        *,
        ctrl_name: Optional[str] = None,
        overwrite: bool = False,
        chase_hz: float = 12.0,
        idle_stop: float = 300.0,
        reason: str = "replaced by a newer bind_view()",
        runs: Optional[list[Run]] = None,
        kept: list[Stroke] = (),
    ):
        """Close the last binder, then make and keep a new one.

        One binder lights the hardware at a time, whatever shows it (a
        notebook widget, a page).

        Args:
            name: The view's name in `cfg.views`.
            drawing: The lines to bind.
            ctrl_name: This controller's runs only. Defaults to every
                connected controller.
            overwrite: Allow replacing an existing view of that name.
            chase_hz: Chase frames per second.
            idle_stop: Seconds with no binding change before the chase
                stops by itself.
            reason: What the closed binder is told.
            runs: The runs to bind, already listed. Defaults to
                `runs(ctrl_name)`.
            kept: Strokes already placed, saved with the view as they
                are.

        Returns:
            The new `ViewBinder`, also kept as `_binder`.

        Raises:
            ValueError: If the view exists and `overwrite` is false.
            KeyError: If `ctrl_name` isn't a connected controller.
        """
        from .view_binder import ViewBinder

        # Before anything can raise: the old binder is gone either way.
        if self._binder is not None:
            old, self._binder = self._binder, None
            await old.close(reason)
            logger.info("bind_view(): closed the previous binder (view %r)", old.name)
        if name in self.cfg.views and not overwrite:
            raise ValueError(f"view {name!r} already exists in the config -- pass overwrite=True to replace it")
        if runs is None:
            runs = await self.runs(ctrl_name)
        self._binder = ViewBinder(
            self, name, drawing, runs, chase_hz=chase_hz, idle_stop=idle_stop, kept=kept
        )
        return self._binder

    async def capture_view(self, name: str, *, timeout: float = 3.0) -> ViewCapture:
        """Capture what every controller in a view shows, right now.

        Reads one live frame, then the live segments, from each controller
        the view's strokes bind (controllers concurrently); read-only.
        Where a stream or `serve_view()` page of this installation
        already has a controller's feed open, the capture takes its next frame and
        latest state from that feed rather than taking the feed away.
        Plot the result with `ViewCapture.plot()`. A controller that isn't
        connected is left out of the capture. Segments are labeled with
        the applied layout's names, and only when that layout is known to
        be live (see `Device.active_layout_source`).

        Args:
            name: The view's name in `cfg.views`.
            timeout: Seconds to wait for each controller's frame.

        Returns:
            The capture.

        Raises:
            KeyError: If there's no view of that name.
            ValueError: If a stroke names a run that the recorded
                boundaries don't produce.
            LiveFeedTimeout: If a controller sends no frame in time
                (another client, such as an open Peek, can hold the feed).

        Warns:
            RuntimeWarning: For a controller in the view that isn't
                connected, and for one with a ledmap active (segment labels
                are then placed by mapped index).

        See Also:
            - [`Device.fetch_live_frame()`][Device.fetch_live_frame]: one
              controller's frame.
            - [Live view](../guides/live-view.md)
        """
        view, ctrls, runs = await self._view_runs(name, "capture_view")

        async def _one(c):
            # A feed already open (a stream, a server) has both, and a
            # one-off fetch would take the live feed away from it.
            shared = await self._feed_frame(c, timeout)
            if shared is not None:
                return shared
            device = self._ctrl[c]
            # One at a time: WLED sends no live frame while a /json request is in flight.
            frame = await device.fetch_live_frame(timeout)
            return frame, (await device.fetch_live())["state"]

        results = await asyncio.gather(*(_one(c) for c in ctrls))
        frames, segments, layouts, names = {}, {}, {}, {}
        for c, (frame, state) in zip(ctrls, results):
            check_segment_order(state, c)
            frames[c] = frame
            segments[c] = State.from_json(state).seg or []
            layouts[c], names[c] = self._live_layout(c, segments[c])
        return ViewCapture(name, view, runs, frames, segments, layouts, names)

    async def stream_view(
        self,
        name: str,
        *,
        fps: float = 10.0,
        stall_after: float = 2.0,
        labels: bool = True,
        timeout: float = 3.0,
    ) -> ViewStream:
        """Stream a view: every controller's LEDs, drawn as they change.

        Keeps one WebSocket open per controller, taking the live feed
        (about 20 frames a second) and the state WLED pushes on every
        change, so segment labels follow layout switches and edits in
        the WLED app. Read-only. The feeds are the installation's own,
        shared with every other stream, `serve_view()` page and
        recording of it, since WLED feeds one client at a time: a second
        stream opens nothing new, and stopping one leaves the feeds to
        the others. Display the result in a notebook cell;
        with the `ipympl` backend (`%matplotlib widget`) the figure
        updates in place, otherwise it's redisplayed twice a second.
        "Stop" (or `await stream.stop()`) closes the feeds. WLED feeds
        one client at a time: if another (an open Peek) takes a feed,
        the status line says so and "Reclaim feed" takes it back.
        Requires `ipywidgets` and matplotlib for display
        (`pip install wled_conductor[widgets]`); `capture()` works
        without.

        Use it to watch effects run; for one still frame, use
        `capture_view()`.

        Args:
            name: The view's name in `cfg.views`.
            fps: The most redraws per second.
            stall_after: Seconds without a frame before a feed is
                reported as taken.
            labels: Whether to draw segment names.
            timeout: Seconds to wait for every controller's first frame.

        Returns:
            The running `ViewStream`.

        Raises:
            KeyError: If there's no view of that name.
            ValueError: If a stroke names a run that the recorded
                boundaries don't produce.
            LiveFeedTimeout: If a controller sends no frame in time (the
                feeds are closed again).

        Warns:
            RuntimeWarning: For a controller in the view that isn't
                connected.

        Example:
            ```python
            %matplotlib widget
            stream = await inst.stream_view("columns")
            stream
            ```

        See Also:
            - [`capture_view()`][capture_view]: one still frame.
            - [`serve_view()`][serve_view]: the same, as a web page.
            - [Live view](../guides/live-view.md#stream-it)
        """
        view, ctrls, runs = await self._view_runs(name, "stream_view")
        stream = ViewStream(self, name, view, runs, ctrls, fps=fps, stall_after=stall_after, labels=labels).start()
        try:
            await stream.wait_for_frames(timeout)
        except Exception:
            await stream.stop()
            raise
        return stream

    async def serve_view(
        self,
        name: Optional[str] = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        open_browser: bool = True,
        recordings_root: Union[str, Path, None] = None,
    ):
        """Serve a view as a live web page, and open it in a browser.

        Starts a web server on the kernel's event loop and returns at
        once; the page draws every controller's LEDs as they change,
        fitted to the window, and follows layout switches and edits in
        the WLED app. Open it in any number of tabs: the server holds
        each controller's live feed once and sends every tab every
        frame. The feeds are the installation's own, shared with
        `stream_view()`, `record_view()` and `capture_view()` in the
        same kernel, so they never take the feed from each other.
        Read-only. `stop()` closes the page and gives the feeds back.

        One server per installation: calling `serve_view()` again first
        stops the previous server (its tabs say so and link to the new
        page), even if the new call then raises, so re-running a cell
        never leaves an old server holding the feeds.

        The page can record (Record and Stop, with a label and a folder),
        as `ViewStream.start_recording()` does. Because the page makes
        the server write files, it can only write under
        `recordings_root`: a folder that's absolute, climbs out with
        `..` or leads out through a symlink is refused. That holds
        whoever opens the page, including a phone on the LAN.

        Use it to watch effects run; for a figure inside the notebook,
        use `stream_view()`, and for a still, `capture_view()`.

        Args:
            name: The view's name in `cfg.views`. Defaults to the first
                view in the config.
            host: The address to listen on. The default only accepts
                this machine; `"0.0.0.0"` serves the LAN too (a phone).
            port: The port to listen on. Defaults to a free one.
            open_browser: Open the page in the default browser.
            recordings_root: The folder the page's recordings go under,
                as `record_view()`'s `folder` takes it (relative: under
                the installation's folder). Defaults to the
                installation's folder,
                `~/.wled_conductor/recordings/<installation>/`.

        Returns:
            The running `ViewServer`; its `url` is the page.

        Raises:
            KeyError: If there's no view of that name, or no view at all.
            ValueError: If a stroke names a run that the recorded
                boundaries don't produce.
            OSError: If the port can't be listened on.

        Warns:
            RuntimeWarning: For a controller in the view that isn't
                connected.

        Example:
            ```python
            server = await inst.serve_view()  # opens a browser tab
            server.url  # 'http://127.0.0.1:53817/view/tree'
            await server.stop()
            ```

        See Also:
            - [`stream_view()`][stream_view]: the figure in a notebook.
            - [Live view](../guides/live-view.md#view-it-in-a-browser)
        """
        from .view_server import ViewServer

        # Before anything can raise: the old server goes either way.
        old, self._server = self._server, None
        replaced = "replaced by a newer serve_view()"
        if old is not None and old.running and port and port == old.port:
            await old.stop(replaced)  # its port is the one wanted
        try:
            if name is None:
                if not self.cfg.views:
                    raise KeyError("no views in the config -- make one with generate_view() or bind_view()")
                name = next(iter(self.cfg.views))
            view, ctrls, runs = await self._view_runs(name, "serve_view")
            server = ViewServer(
                self, name, view, runs, ctrls, host=host, port=port,
                recordings_root=self._recordings_folder(recordings_root),
            )
            await server.start(open_browser=open_browser)
        except BaseException:
            if old is not None:
                await old.stop(replaced)
            raise
        if old is not None:
            # After the new one holds the feeds: they stay open throughout.
            await old.stop(replaced, moved_to=server.url)
        self._server = server
        return server

    async def record_view(
        self,
        name: str,
        seconds: float,
        *,
        fps: Optional[float] = None,
        label: Optional[str] = None,
        folder: Union[str, Path, None] = None,
        timeout: float = 3.0,
    ) -> Recording:
        """Record a view for a while, with what produced it, to disk.

        Opens a stream of the view (nothing is drawn), records it with
        `ViewStream.record()`, and closes it again. Read-only. Pushes
        made while it records (from another task) are recorded too.

        Use it from a script; to record a stream you're already
        watching, call its `record()` instead, since WLED feeds one
        client at a time.

        Args:
            name: The view's name in `cfg.views`.
            seconds: How long to record.
            fps: The most frames kept per second per controller.
                Defaults to every frame (about 20 a second).
            label: A free-text label stored with it.
            folder: Where the recording's directory goes: a relative
                path is under the installation's folder, an absolute
                one is used as is. Defaults to the installation's
                folder, `~/.wled_conductor/recordings/<installation>/`.
            timeout: Seconds to wait for every controller's first frame.

        Returns:
            The recording.

        Raises:
            KeyError: If there's no view of that name.
            ValueError: If a stroke names a run that the recorded
                boundaries don't produce.
            LiveFeedTimeout: If a controller sends no frame in time.

        Warns:
            RuntimeWarning: For a controller in the view that isn't
                connected, one that sent no frames while recording, or
                one whose frame size changed.

        Example:
            ```python
            rec = await inst.record_view("columns", 10, label="rain")
            ```

        See Also:
            - [`recordings()`][recordings]: list them.
            - [`replay()`][replay]: bring back the recorded look.
            - [Live view](../guides/live-view.md#record-it)
        """
        stream = await self.stream_view(name, timeout=timeout)
        try:
            return await stream.record(seconds, fps=fps, label=label, folder=folder)
        finally:
            await stream.stop()

    def recordings(self, last: Optional[int] = 20, *, folder: Union[str, Path, None] = None) -> Recordings:
        """Return the most recent recordings in a folder, oldest first.

        Printed, each is one line: its id, label, view, length and frame
        counts. Lists one folder's recordings, not its subfolders'.

        Args:
            last: How many to return. `None` returns every one.
            folder: The folder, as `record_view()` takes it: relative
                paths are under the installation's folder. Defaults to
                the installation's folder,
                `~/.wled_conductor/recordings/<installation>/`.

        Returns:
            The recordings, a list of `Recording`s.

        See Also:
            - [`record_view()`][record_view]: make one.
            - [Live view](../guides/live-view.md#record-it)
        """
        return list_recordings(self._recordings_folder(folder), last=last)

    def _recordings_folder(self, folder: Union[str, Path, None] = None) -> Path:
        """Resolve a recordings folder as `record_view()` takes it.

        Args:
            folder: A folder; relative paths are under the installation's
                folder. Defaults to the installation's folder.

        Returns:
            The folder's path.
        """
        base = installation_folder(self.cfg.name or "unnamed", self._recording_dir)
        if folder is None:
            return base
        return base / Path(folder).expanduser()

    async def _view_runs(self, name: str, caller: str) -> tuple[View, list[str], dict[str, Run]]:
        """Look up a view, its connected controllers and the runs it binds.

        Fetches the controllers' buses first where needed.

        Args:
            name: The view's name in `cfg.views`.
            caller: The public method's name, for the warning.

        Returns:
            `(view, ctrl_names, {run_id: Run})`.

        Raises:
            KeyError: If there's no view of that name.
            ValueError: If a stroke names a run the boundaries don't
                produce.

        Warns:
            RuntimeWarning: For a controller in the view that isn't
                connected.
        """
        if name in self.cfg.views:
            wanted = {s.run.split(".", 1)[0] for s in self.cfg.views[name].strokes}
            for c in wanted & set(self._ctrl):
                if self._ctrl[c].buses is None:
                    await self._ctrl[c].fetch_buses()
        return self._view_runs_now(name, caller, stacklevel=4)

    def _view_runs_now(
        self, name: str, caller: str = "serve_view", *, stacklevel: int = 3
    ) -> tuple[View, list[str], dict[str, Run]]:
        """Return `_view_runs()` for controllers whose buses are fetched.

        Never awaits, so a caller can catch its warnings.

        Args:
            name: The view's name in `cfg.views`.
            caller: The public method's name, for the warning.
            stacklevel: The warning's stack level.

        Returns:
            `(view, ctrl_names, {run_id: Run})`.

        Raises:
            KeyError: If there's no view of that name.
            ValueError: If a stroke names a run the boundaries don't
                produce.

        Warns:
            RuntimeWarning: For a controller in the view that isn't
                connected.
        """
        if name not in self.cfg.views:
            raise KeyError(f"no view {name!r} in the config (have: {sorted(self.cfg.views)})")
        view = self.cfg.views[name]
        wanted = {s.run.split(".", 1)[0] for s in view.strokes}
        missing = sorted(wanted - set(self._ctrl))
        if missing:
            warnings.warn(
                f"{caller}({name!r}): {missing} not connected; left out.",
                RuntimeWarning,
                stacklevel=stacklevel,
            )
        ctrls = [c for c in self._ctrl if c in wanted]
        runs = {r.id: r for r in self._runs_now(ctrls)}
        unknown = sorted(
            s.run for s in view.strokes if s.run.split(".", 1)[0] in ctrls and s.run not in runs
        )
        if unknown:
            raise ValueError(
                f"view {name!r} binds run(s) {unknown} that the recorded boundaries don't "
                f"produce (have: {sorted(runs)})"
            )
        return view, ctrls, runs

    def _acquire_feed(self, ctrl_name: str) -> LiveFeed:
        """Return a controller's live feed, opening it for the first user.

        WLED sends its live feed to one client at a time, so every
        stream, server and recording of this installation shares one
        feed per controller. Each `_acquire_feed()` must be matched by
        one `_release_feed()`.

        Args:
            ctrl_name: The controller.

        Returns:
            The feed, started (or restarted, if it had ended).
        """
        feed = self._feeds.get(ctrl_name)
        if feed is None:
            feed = self._feeds[ctrl_name] = LiveFeed(self._ctrl[ctrl_name])
        self._feed_users[ctrl_name] = self._feed_users.get(ctrl_name, 0) + 1
        if not feed.running:
            feed.start()
        return feed

    async def _release_feed(self, ctrl_name: str) -> None:
        """Give back a feed from `_acquire_feed()`; the last user closes it.

        Args:
            ctrl_name: The controller.
        """
        users = self._feed_users.get(ctrl_name, 0) - 1
        if users > 0:
            self._feed_users[ctrl_name] = users
            return
        self._feed_users.pop(ctrl_name, None)
        feed = self._feeds.pop(ctrl_name, None)
        if feed is not None:
            await feed.stop()

    async def _feed_frame(self, ctrl_name: str, timeout: float):
        """Return a fresh frame and the state from a controller's running feed.

        Args:
            ctrl_name: The controller.
            timeout: Seconds to wait for a frame newer than the call.

        Returns:
            `(frame, state)`, or `None` when no feed is running.

        Raises:
            LiveFeedTimeout: If no new frame arrives in time.
        """
        from .live_view import LiveFeedTimeout

        feed = self._feeds.get(ctrl_name)
        if feed is None or not feed.running or feed.state is None:
            return None
        seen = feed.frame_count
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while feed.frame_count == seen or feed.frame is None:
            if loop.time() > deadline:
                raise LiveFeedTimeout(
                    f"{ctrl_name}: no live frame within {timeout:g}s on the open feed. WLED "
                    "feeds one live client at a time; close any WLED UI with Peek open."
                )
            await asyncio.sleep(0.01)
        return feed.frame, feed.state

    def _live_layout(self, ctrl_name: str, segments: list[Segment]) -> tuple[Optional[str], dict[int, str]]:
        """Return the layout live segments are on, and its segment names.

        Trusted only when the controller's layout is known (not just a
        stored one `create()` couldn't confirm) and the live segments'
        ids and bounds are still what was applied; anything else (an
        edit in the WLED app, say) would put stale names on the view.

        Args:
            ctrl_name: The controller.
            segments: Its live segments.

        Returns:
            `(layout_name, {segment_id: name})`, or `(None, {})`.
        """
        device = self._ctrl[ctrl_name]
        applied = device.applied_layout
        if device.active_layout_source == "stored" or applied is None:
            return None, {}
        want = {(e["id"], e.get("start"), e.get("stop")) for e in applied.entries if (e.get("stop") or 0) > (e.get("start") or 0)}
        live = {(seg.id, seg.start, seg.stop) for seg in segments if (seg.stop or 0) > (seg.start or 0)}
        if want != live:
            return None, {}
        return device.active_layout, {sid: n for n, sid in device.named_seg_index.items() if n}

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

        See Also:
            - [`bisect_boundary()`][bisect_boundary]: home in on the exact
              pixel.
            - [`boundary_slider()`][boundary_slider]: browse pixels in a
              notebook.
            - [`mark_boundary()`][mark_boundary]: record what you found.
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
        keeps its own commands off `state_history`. Logs the result, or the
        abort, at `INFO` (see `show_log()`).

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

        See Also:
            - [`ruler_sweep()`][ruler_sweep]: a coarse pass first.
            - [`boundary_slider()`][boundary_slider]: browse pixels in a
              notebook.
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
                    logger.info("%s[%s] bisect_boundary aborted", ctr_name, seg_id)
                    return None
                elif answer == "y":
                    high = mid
                else:
                    low = mid + 1
            logger.info("%s[%s] converged: idx=%s", ctr_name, seg_id, low)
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
        Requires `ipywidgets` (`pip install wled_conductor[widgets]`).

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

        See Also:
            - [`ruler_sweep()`][ruler_sweep],
              [`bisect_boundary()`][bisect_boundary]: the non-notebook tools.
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

        A controller that loads a synced preset (`state(ps=...)`) saved
        with segment bounds takes on the layout recorded with it: segment
        names, tags, `active_layout` and the device-facts store follow, as
        after `set_layout()`, and `curr_layout` too when every such
        controller agrees. Other preset and playlist loads leave the layout
        as it was.

        Returns:
            Each controller's `update()` result, in `ctrl` order.

        Raises:
            WLEDError: The first controller failure, in `ctrl` order, after
                every controller has finished. Further failures are
                reported in a `RuntimeWarning`.

        Each push that sends something is logged (see `push_log()`).

        See Also:
            - [`demo_sync()`][demo_sync]: push, hold, then revert.
            - [`sync_save()`][sync_save]: push and save as a preset.
            - [`revert()`][revert]: step back.
            - [`push_log()`][push_log]: every look pushed, replayable.
            - [Queue, sync and history](../concepts/sync.md)
        """
        return await self._sync()

    async def _sync(self, save: Optional[dict] = None) -> list:
        """Push every controller's pending diff and log the push.

        Args:
            save: `{"id": ..., "name": ...}` when the push is a
                `sync_save()`, for its log row.

        Returns:
            Each controller's `update()` result, in `ctrl` order.
        """
        preset_loads = {
            c.ctrl_name: c.state.ps for c in self.ctrl if "ps" in c.state._updated
        }
        # return_exceptions=True: rebuild seg_idx only after every rollback has finished.
        results = await asyncio.gather(
            *(c.update() for c in self.ctrl), return_exceptions=True
        )
        loaded = [
            c for c, r in zip(self.ctrl, results)
            if c.ctrl_name in preset_loads and not isinstance(r, BaseException)
        ]
        adopted = [
            c.active_layout for c in loaded
            if self._adopt_preset_layout(c, preset_loads[c.ctrl_name])
        ]
        if adopted and len(adopted) == len(loaded) and len(set(adopted)) == 1:
            self.curr_layout = adopted[0]
        self._rebuild_seg_idx()
        self._log_push(
            "sync_save" if save else "sync",
            [c for c, r in zip(self.ctrl, results) if not isinstance(r, BaseException)],
            save=save,
        )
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
    
    def _adopt_preset_layout(self, device: Device, preset_id) -> bool:
        """Have a device take on the layout a just-loaded synced preset recorded.

        Skipped, with a `RuntimeWarning`, if the device's preset no longer
        has the recorded name (overwritten outside `sync_save()`).

        Args:
            device: A device that just loaded `preset_id`.
            preset_id: The loaded preset id.

        Returns:
            Whether a layout was adopted.
        """
        if not isinstance(preset_id, int):
            return False
        rec = self._synced_presets.devices_for(preset_id).get(device.device_identity.key)
        if not rec or not rec.get("layout"):
            return False
        preset = device.presets.get(preset_id)
        if preset is None or preset.n != rec["name"]:
            warnings.warn(
                f"{device!r}: preset {preset_id} was synced as {rec['name']!r} but is now "
                f"{preset.n if preset else None!r} on the controller -- not adopting its "
                f"recorded layout {rec['layout'].get('layout')!r}.",
                RuntimeWarning,
                stacklevel=3,
            )
            return False
        layout = rec["layout"]
        layout_name = layout.get("layout")
        device._adopt_preset_layout(
            layout_name, layout.get("entries") or [], self._layout_tags(device.ctrl_name, layout_name)
        )
        return True

    def _preset_layout_record(self, device: Device) -> Optional[dict]:
        """Return the layout record a segment-bounds save should carry.

        The device's `applied_layout`, if its live geometry still matches;
        otherwise `None` (warning on a mismatch), since the preset then
        holds geometry no known layout describes.

        Args:
            device: The device just saved to.

        Returns:
            The `device_state` `"applied"` record, or `None`.
        """
        applied = device.applied_layout
        if applied is None or applied.layout is None:
            return None
        diffs, missing, extra = compare_layout(
            applied.as_layout_entries(), device.state.seg or [], device.diff_context()
        )
        if geometry_mismatches(diffs, missing, extra):
            warnings.warn(
                f"{device!r}: live segments don't match layout {applied.layout!r} "
                "(changed outside set_layout()?) -- the preset is saved without a "
                "recorded layout, so loading it won't restore one.",
                RuntimeWarning,
                stacklevel=3,
            )
            return None
        return applied.to_record()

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

        With `save_segment_bounds`, each controller's record also notes the
        layout it's on, so a later `state(ps=<id>).sync()` restores that
        layout's segment names and tags along with its geometry (see
        `sync()`).

        To backfill a newly added controller, rebuild the look targeted at
        it and call `sync_save(name, id=<existing id>, overwrite=True,
        ctrl_names=[<new ctrl>])`; the write joins that id's record.
        `sync_coverage()` shows which controllers are missing which ids.
        Logs a one-line summary at `INFO` (see `show_log()`).

        The synced-preset store is shared by every installation, but only
        this installation's controllers' records count here: another
        installation's preset at the same id doesn't make it taken or
        trigger a warning.

        Args:
            name: The preset name.
            id: A preset id (1-250), or a `(start, stop)` range to pick
                from (stop exclusive). Defaults to any id in 1-250. Without
                `overwrite`, a specific id must be free everywhere and a
                range picks the lowest id free everywhere and not recorded
                as synced on any of this installation's controllers.
            overwrite: Allow replacing existing presets. With a range, picks
                the lowest id not yet recorded as synced on this
                installation's controllers, so repeated calls fill the
                range forward.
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
                this installation's controllers that this call doesn't
                target (see `ctrl_names`), the save doesn't show
                up under `name` in a controller's presets within a few
                seconds, or a controller's live
                segments don't match its layout (saved without a layout).

        See Also:
            - [`sync_coverage()`][sync_coverage]: what's missing where.
            - [Presets and palettes](../guides/presets-palettes.md)
        """
        targets = self._save_targets(ctrl_names)
        staged_playlist = [n for n in targets if "playlist" in self._ctrl[n].state._updated]
        if staged_playlist:
            raise ValueError(
                f"A playlist is staged on {staged_playlist}; sync_save() would save "
                f"the live look and only start the playlist -- use "
                f"sync_save_playlist() to save a playlist."
            )
        self._check_save_id(id, overwrite)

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
        self._check_preset_name(full_name, prepend_layout)

        _id = self._resolve_save_id(id, overwrite, targets)
        self._warn_diverged_name("sync_save", _id, full_name, targets)
        await self._presync_preset_loads(targets)

        for n in targets:
            self._ctrl[n].set_state_kwargs(
                psave=_id, n=full_name, sb=save_segment_bounds, ib=save_brightness
            )
        await self._sync(save={"id": _id, "name": full_name})
        self._warn_unsaved("sync_save", _id, full_name, targets)

        layouts = {}
        if save_segment_bounds:
            for n in targets:
                rec = self._preset_layout_record(self._ctrl[n])
                if rec is not None:
                    layouts[self.identity_by_ctrl[n].key] = rec
        identity_keys = [self.identity_by_ctrl[n].key for n in targets]
        self._synced_presets.mark_synced(_id, full_name, identity_keys, layouts)

        logger.info("Saved %r to preset id %s on %d controller(s): %s", full_name, _id, len(targets), targets)

    async def sync_save_playlist(
        self,
        name: str,
        presets: list[int],
        dur: Union[int, list[int]],
        transition: Union[int, list[int]] = 7,
        repeat: int = 0,
        end: int = 0,
        id: Optional[int | tuple[int, int]] = None,
        overwrite: bool = False,
        ctrl_names: Optional[list[str]] = None,
    ) -> None:
        """Save a playlist of synced presets under one id on every controller.

        Use it to cycle through looks with no Python running: save each
        look with `sync_save()`, then save a playlist of their ids here.
        To start a playlist without saving it, use `state(playlist=...)`.

        Saving also starts the playlist on every target at once. Each
        controller then times it with its own clock, so the controllers
        drift apart slowly; loading the saved preset everywhere
        (`state(ps=<id>).sync()`) starts them in step again. Each
        controller plays its own preset under each id, which is why the
        presets should be synced ones. WLED's shuffle option isn't offered:
        every controller would shuffle differently.

        The id is chosen as in `sync_save()`, but never one of the
        playlist's own presets. It's recorded as synced with no layout, so
        loading it leaves `curr_layout` alone, and the layouts of the
        presets it plays aren't followed. A staged preset load is pushed
        first, on its own; other pending changes ride along, and the
        playlist then replaces them. Logs a one-line summary at `INFO` (see
        `show_log()`).

        Args:
            name: The playlist preset's name.
            presets: The preset ids to play, in order (1-250, up to 100).
            dur: How long each preset shows, in 100 ms units (a minute is
                `60 * 10`): one value for all, or one per preset. 0 holds
                a preset until the playlist is advanced (`state(np=True)`).
            transition: The crossfade into each preset, in 100 ms units:
                one value for all, or one per preset. Defaults to 7 (WLED's
                default 700 ms), the same on every controller.
            repeat: How many times to play the list; 0 loops forever.
            end: A preset to load when the playlist finishes (with
                `repeat` above 0): 0 for none, 255 for the preset showing
                before it started.
            id: A preset id (1-250) or a `(start, stop)` range, as in
                `sync_save()`.
            overwrite: Allow replacing an existing preset, as in
                `sync_save()`.
            ctrl_names: Controllers to save to. Defaults to all.

        Raises:
            KeyError: If `ctrl_names` includes an unknown controller.
            ValueError: If `presets` is empty, too long, or has an id a
                target has no preset under; a `dur` or `transition` list
                doesn't match `presets`; `repeat`, `end` or `id` is invalid
                (including an `id` in `presets`); no id is available; or
                `name` exceeds WLED's 32-byte preset name limit.

        Warns:
            RuntimeWarning: If a preset in the playlist isn't recorded as
                synced on a target, the id is recorded under a different
                name on this installation's controllers that this call
                doesn't target, or the save doesn't show up as a playlist
                named `name` in a controller's presets within a few
                seconds.

        See Also:
            - [`sync_save()`][sync_save]: save the looks it plays.
            - [Presets and palettes](../guides/presets-palettes.md#cycle-presets-with-a-playlist)
        """
        targets = self._save_targets(ctrl_names)
        presets = list(presets)
        if not presets:
            raise ValueError("presets is empty -- a playlist needs at least one preset.")
        if len(presets) > 100:
            raise ValueError(f"WLED plays at most 100 presets in a playlist, got {len(presets)}.")
        bad = [p for p in presets if not (isinstance(p, int) and 1 <= p <= 250)]
        if bad:
            raise ValueError(f"Preset ids must be 1-250, got {bad}.")
        durs = self._per_preset("dur", dur, len(presets))
        transitions = self._per_preset("transition", transition, len(presets))
        if not isinstance(repeat, int) or repeat < 0:
            raise ValueError(f"repeat must be 0 (loop forever) or a positive count, got {repeat!r}.")
        if not isinstance(end, int) or not (0 <= end <= 250 or end == 255):
            raise ValueError(
                f"end must be a preset id (1-250), 0 for none or 255 for the "
                f"preset showing before, got {end!r}."
            )
        self._check_save_id(id, overwrite)
        if isinstance(id, int) and id in presets:
            raise ValueError(f"Preset id {id} is in the playlist itself -- choose another id.")
        self._check_preset_name(name)
        missing = {
            p: [n for n in targets if self._ctrl[n].presets.get(p) is None]
            for p in dict.fromkeys(presets)
        }
        missing = {p: ns for p, ns in missing.items() if ns}
        if missing:
            raise ValueError(
                f"No preset under these ids on these controllers: {missing} -- "
                f"save the look there first (sync_save())."
            )

        _id = self._resolve_save_id(id, overwrite, targets, exclude=set(presets))
        self._warn_diverged_name("sync_save_playlist", _id, name, targets)
        unsynced = {
            p: [
                n for n in targets
                if not self._synced_presets.devices_for(p, [self.identity_by_ctrl[n].key])
            ]
            for p in dict.fromkeys(presets)
        }
        unsynced = {p: ns for p, ns in unsynced.items() if ns}
        if unsynced:
            warnings.warn(
                f"sync_save_playlist(): presets aren't recorded as synced on these "
                f"controllers: {unsynced} -- each plays whatever it has saved under "
                f"that id, which may not be the same look.",
                RuntimeWarning,
                stacklevel=2,
            )
        await self._presync_preset_loads(targets)

        for n in targets:
            self._ctrl[n].set_state_kwargs(
                psave=_id,
                n=name,
                o=True,
                playlist={
                    "ps": list(presets),
                    "dur": list(durs),
                    "transition": list(transitions),
                    "repeat": repeat,
                    "end": end,
                },
            )
        await self._sync(save={"id": _id, "name": name})
        self._warn_unsaved("sync_save_playlist", _id, name, targets, playlist=True)

        identity_keys = [self.identity_by_ctrl[n].key for n in targets]
        self._synced_presets.mark_synced(_id, name, identity_keys)

        logger.info(
            "Saved playlist %r (presets %s) to preset id %s on %d controller(s): %s",
            name, presets, _id, len(targets), targets,
        )

    def _save_targets(self, ctrl_names: Optional[list[str]]) -> list[str]:
        """Return the controllers a save writes to, checked.

        Args:
            ctrl_names: The controllers asked for, or `None` for all.

        Returns:
            The controller names.

        Raises:
            KeyError: If one isn't in this installation.
            ValueError: If `ctrl_names` is empty.
        """
        targets = ctrl_names if ctrl_names is not None else list(self._ctrl)
        unknown = [n for n in targets if n not in self._ctrl]
        if unknown:
            raise KeyError(
                f"Not a controller in this Installation: {unknown} (have: {list(self._ctrl)})."
            )
        if not targets:
            raise ValueError("ctrl_names was given but empty -- nothing to save to.")
        return targets

    @staticmethod
    def _check_save_id(id, overwrite: bool) -> None:
        """Check a save's `id` (an id or a range) and `overwrite`.

        Raises:
            ValueError: If the id or range is out of bounds, or
                `overwrite` is set without one.
        """
        if id is not None and not isinstance(id, tuple) and not (1 <= id <= 250):
            raise ValueError(f"Preset ids must be 1-250, got {id}.")
        if isinstance(id, tuple):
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

    @staticmethod
    def _check_preset_name(full_name: str, prefixed: bool = False) -> None:
        """Refuse a preset name over WLED's 32-byte limit.

        WLED's `savePreset()` truncates longer names silently.

        Args:
            full_name: The name as it will be saved.
            prefixed: Whether it carries a layout prefix, for the message.

        Raises:
            ValueError: If it's over 32 UTF-8 bytes.
        """
        name_bytes = len(full_name.encode("utf-8"))
        if name_bytes > 32:
            raise ValueError(
                f"{full_name!r} is {name_bytes} bytes, over WLED's 32-byte "
                f"limit for the preset 'n' field ({name_bytes - 32} byte(s) "
                f"too long) -- firmware truncates this silently. Shorten "
                f"the name" + (" or the layout name" if prefixed else "") + "."
            )

    @staticmethod
    def _per_preset(field_name: str, value: Union[int, list[int]], count: int) -> list[int]:
        """Expand a playlist timing to one value per preset.

        Args:
            field_name: `"dur"` or `"transition"`, for messages.
            value: One value for every preset, or a list of them.
            count: How many presets the playlist has.

        Returns:
            One value per preset.

        Raises:
            ValueError: If a list's length doesn't match, or a value isn't
                a whole number 0 or more.
        """
        values = [value] * count if isinstance(value, int) else list(value)
        if len(values) != count:
            raise ValueError(
                f"{field_name} has {len(values)} values for {count} presets -- give "
                f"one per preset, or a single value for all."
            )
        if any(not isinstance(v, int) or v < 0 for v in values):
            raise ValueError(
                f"{field_name} values are whole numbers of 100 ms, 0 or more; got {values}."
            )
        return values

    def _resolve_save_id(self, id, overwrite: bool, targets: list[str], exclude=()) -> int:
        """Pick the preset id a save writes to.

        Re-reads the synced-preset store, and only consults this
        installation's controllers' records in it.

        Args:
            id: A preset id, a `(start, stop)` range, or `None` for any.
            overwrite: Whether an occupied id may be replaced.
            targets: The controllers saved to.
            exclude: Ids never picked from a range.

        Returns:
            The preset id.

        Raises:
            ValueError: If a specific id is occupied without `overwrite`,
                or no id is available.
        """
        self._synced_presets.load()
        own_keys = list(self.ctrl_by_identity_key)
        if id is not None and not isinstance(id, tuple):
            populated_elsewhere = [
                n for n in targets if id in self._ctrl[n]._populated_preset_slots
            ]
            if populated_elsewhere and not overwrite:
                raise ValueError(
                    f"Preset id {id} is already in use on {populated_elsewhere} -- "
                    f"pass overwrite=True to replace it."
                )
            return id
        candidate_space = [i for i in (range(*id) if id else range(1, 251)) if i not in exclude]
        if not overwrite:
            available = sorted(
                i for i in self._available_preset_sync_slots(targets)
                if i in candidate_space and not self._synced_presets.is_synced(i, own_keys)
            )
            if not available:
                raise ValueError(
                    f"No preset id free across {targets} in "
                    f"{'range ' + str(id) if id else 'the full 1-250 space'} -- "
                    f"pass overwrite=True to reuse an already-occupied, non-synced id."
                )
            return available[0]
        unsynced = [i for i in candidate_space if not self._synced_presets.is_synced(i, own_keys)]
        if not unsynced:
            raise ValueError(
                f"Every id in {id} is already Installation-synced -- nothing "
                f"left to claim. Use clear_synced_store({id}) first if you "
                f"want to redo some of them."
            )
        return unsynced[0]

    def _warn_diverged_name(self, caller: str, _id: int, name: str, targets: list[str]) -> None:
        """Warn if a save leaves an id under two names in this installation.

        That's when the id is recorded under another name on this
        installation's controllers that the save doesn't target.
        """
        identity_keys = {self.identity_by_ctrl[n].key for n in targets}
        existing = self._synced_presets.devices_for(_id, self.ctrl_by_identity_key)
        stale = {
            k: e for k, e in existing.items()
            if k not in identity_keys and e["name"] != name
        }
        if stale:
            stale_ctrls = sorted(self.ctrl_by_identity_key.get(k, k) for k in stale)
            warnings.warn(
                f"{caller}(): preset id {_id} is recorded as "
                f"{sorted({e['name'] for e in stale.values()})} on {stale_ctrls}, which "
                f"this call doesn't target -- writing {name!r} here will leave "
                f"those controllers with a diverged name for the same id.",
                RuntimeWarning,
                stacklevel=3,
            )

    async def _presync_preset_loads(self, targets: list[str]) -> None:
        """Push a staged `ps`/`pl` on its own, before a save.

        WLED applies a preset load asynchronously, so a save in the same
        request would race it; and it handles a `ps` instead of a
        `playlist` in the same request.
        """
        if any(
            "ps" in self._ctrl[n].state._updated or "pl" in self._ctrl[n].state._updated
            for n in targets
        ):
            await self.sync()

    def _warn_unsaved(
        self, caller: str, _id: int, name: str, targets: list[str], playlist: bool = False
    ) -> None:
        """Warn about targets whose presets don't show the save.

        Args:
            caller: The saving method's name, for the message.
            _id: The preset id saved.
            name: The name saved.
            targets: The controllers saved to.
            playlist: Whether the save was a playlist, which the preset
                must then be.
        """
        mismatched = [
            n for n in targets
            if self._ctrl[n].presets.get(_id) is None
            or self._ctrl[n].presets[_id].n != name
            or (playlist and not self._ctrl[n].presets[_id].is_playlist)
        ]
        if mismatched:
            warnings.warn(
                f"{caller}(): preset {_id} didn't show up as "
                + ("a playlist named " if playlist else "")
                + f"{name!r} in presets.json on {mismatched} within a few seconds of "
                f"saving -- the save may not have landed, or the controller renamed "
                f"it. Check that controller's actual presets.json before saving "
                f"again into this id range.",
                RuntimeWarning,
                stacklevel=3,
            )

    def sync_coverage(self) -> dict:
        """Report which controllers are missing each synced preset.

        Read-only, no network I/O. Backfill a gap with
        `sync_save(..., id=<id>, overwrite=True, ctrl_names=[...])`.
        Only ids synced on this installation's controllers are reported;
        another installation's presets aren't gaps here.

        Returns:
            `{preset_id: [ctrl_name, ...]}` for every id synced on some of
            this installation's connected controllers but not all of
            them. Fully covered ids are omitted.
        """
        gaps = {}
        all_keys = set(self.ctrl_by_identity_key)
        self._synced_presets.load()
        for preset_id in self._synced_presets.all_ids(all_keys):
            recorded_keys = set(self._synced_presets.devices_for(preset_id, all_keys))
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

        Only this installation's connected controllers' records are
        forgotten. Another installation's records for the same ids, and
        those of a controller that's unreachable now, are kept.

        Args:
            id_or_range: A preset id, or a `(start, stop)` range (stop
                exclusive).
        """
        ids = [id_or_range] if isinstance(id_or_range, int) else list(range(*id_or_range))
        self._synced_presets.clear(ids, self.ctrl_by_identity_key)

    async def push_palette(
        self,
        stops: list[list],
        name: str,
        *,
        targets: Optional[list[str]] = None,
        slot: Optional[int] = None,
    ) -> dict:
        """Write identical custom-palette gradient data to every target.

        The shared primitive behind `propagate_palette()` and
        `palette_builder()`'s push button: every surviving target ends up
        with byte-identical gradient stops in the same custom-palette slot
        (`/palette<slot>.json`), recorded under `name` in the
        synced-palette store, so `inst.palettes[name]` is that palette on
        every target. A slot is id `200 - slot` on WLED 16.0+ and
        `255 - slot` before, so targets on either side of 16.0 each get
        their own id, and the palette's value resolves to it. Each
        device's write is a single file upload, so a failure on one
        device never leaves it half-written.

        Use it when you have the gradient in code. For a palette made in WLED's
        own editor, use `propagate_palette()`; to design one in a notebook,
        `palette_builder()`. Logs a one-line summary at `INFO` (see
        `show_log()`).

        Args:
            stops: Gradient stops, `[[pos, r, g, b], ...]` -- from
                `palette_sync.build_custom_palette_stops()`, or read off an
                existing device's `PaletteGradient.stops`.
            name: The palette's name. `inst.palettes[name]` and its
                identifier (`"dusk"` is `inst.palettes.Dusk`) reach
                it. The name is kept only in the synced-palette store:
                WLED doesn't name custom palettes, and its UI shows this
                one as `~ Custom <slot> ~`. Pushing a name that's already
                synced replaces that palette in its slot. `""` leaves it
                unnamed, as `Custom<slot>`.
            targets: Controllers to write to. Defaults to all.
            slot: The custom-palette slot to use on every target (0 is a
                controller's first custom palette). Defaults to the slot
                `name` already has on the targets, else the lowest slot
                free on all of them: the busiest target's next one, where
                a plain `/cpal.htm` upload there would land.

        Returns:
            `{"palette": Palette, "slot": int, "ids": {ctrl_name: id},
            "succeeded": [ctrl_name, ...], "failed": {ctrl_name:
            reason}}`.

        Raises:
            KeyError: If `targets` includes an unknown controller.
            ValueError: If `targets` is empty; `name` has no letters or
                digits, or reads as a built-in palette's or a
                `Custom<n>`/`Usermod<n>` identifier; `name` is synced at
                different slots on different targets and `slot` isn't
                given; the slot `name` has holds another palette on a
                target without it; or `slot` is outside a target's
                custom-palette range.

        Warns:
            RuntimeWarning: If the slot leaves a gap below a target's
                existing custom palettes, which WLED fills with gray
                placeholders.

        See Also:
            - [`propagate_palette()`][propagate_palette],
              [`palette_builder()`][palette_builder]
            - [`build_custom_palette_stops()`][wled_conductor.palette_sync.build_custom_palette_stops]:
              stops from named colors.
            - [Palettes and
              presets](../concepts/palettes-presets.md#custom-palettes)
        """
        targets = targets if targets is not None else list(self._ctrl)
        unknown = [n for n in targets if n not in self._ctrl]
        if unknown:
            raise KeyError(
                f"Not a controller in this Installation: {unknown} (have: {list(self._ctrl)})."
            )
        if not targets:
            raise ValueError("targets was given but empty -- nothing to push to.")

        key = self._synced_palette_key(name)
        held: dict[str, int] = {}
        if key is not None:
            for n in targets:
                for s, held_name in self._synced_palettes.names_for(self.identity_by_ctrl[n].key).items():
                    if _palette_key(held_name) == key:
                        held[n] = s
        next_free = {n: self._ctrl[n].info.get("cpalcount") or 0 for n in targets}
        if slot is None and held:
            if len(set(held.values())) > 1:
                raise ValueError(
                    f"push_palette(): {name!r} is synced at different slots {held}; "
                    f"pass slot= to choose one (the name moves there)."
                )
            slot = next(iter(held.values()))
            taken = [n for n in targets if n not in held and next_free[n] > slot]
            if taken:
                raise ValueError(
                    f"push_palette(): {name!r} is in slot {slot}, which holds another "
                    f"palette on {taken}; pass slot= to choose one."
                )
        elif slot is None:
            slot = max(next_free.values())
        ids: dict[str, int] = {}
        for n in targets:
            device = self._ctrl[n]
            pid = device.custom_palette_base - slot
            if slot < 0 or pid < device._static_count:
                raise ValueError(
                    f"push_palette(): slot {slot} is outside {n}'s custom-palette range "
                    f"(0-{device.custom_palette_base - device._static_count})."
                )
            ids[n] = pid

        failed: dict[str, str] = {}
        write_targets = []
        for n in targets:
            device = self._ctrl[n]
            if slot + 1 > device.custom_palette_max:
                failed[n] = (
                    f"{n} ({device.info.get('arch', '?')}) is full at "
                    f"{device.custom_palette_max}/{device.custom_palette_max} custom "
                    f"palettes -- that's this chip's own ceiling, not a bug here. "
                    f"Free up a slot, or replace this controller."
                )
                continue
            if next_free[n] < slot:
                warnings.warn(
                    f"push_palette(): placing slot {slot} on {n} leaves a "
                    f"{slot - next_free[n]}-slot gap below its existing custom "
                    f"palettes -- WLED will backfill it with gray placeholders, "
                    f"consuming {slot - next_free[n]} extra of its custom-palette slots.",
                    RuntimeWarning,
                )
            write_targets.append(n)

        succeeded: list[str] = []
        for n in write_targets:
            device = self._ctrl[n]
            try:
                await device.write_custom_palette(ids[n], stops)
            except Exception as e:
                failed[n] = f"{type(e).__name__}: {e}"
                continue
            self._record_synced_palette(n, slot, name)
            try:
                await device.update_palettes()
            except Exception as e:
                failed[n] = f"written, but re-reading its palettes failed: {type(e).__name__}: {e}"
                continue
            succeeded.append(n)

        palette = Palette(name, key or f"Custom{slot}", "custom")
        where = f"id {next(iter(ids.values()))}" if len(set(ids.values())) == 1 else f"ids {ids}"
        logger.info(
            "Pushed %s to custom palette slot %s (%s) on %d controller(s): %s%s",
            palette.key, slot, where, len(succeeded), succeeded,
            f"; failed: {failed}" if failed else "",
        )
        return {
            "palette": palette,
            "slot": slot,
            "ids": ids,
            "succeeded": succeeded,
            "failed": failed,
        }

    def _synced_palette_key(self, name: str) -> Optional[str]:
        """Return the identifier a synced palette's name gives it.

        Returns:
            The identifier, or `None` for `""` (unnamed).

        Raises:
            ValueError: If the name has no letters or digits, or reads as
                a built-in palette or a `Custom<n>`/`Usermod<n>` fallback.
        """
        if not name:
            return None
        key = _palette_key(name)
        if key is None:
            raise ValueError(f"palette name {name!r} has no letters or digits")
        builtin = {p.key for p in BUILTIN_PALETTES} | {
            v.key for c in self.ctrl if c.palettes is not None
            for v in c.palettes if v.kind in ("builtin", "state_defined")
        }
        if key in builtin or _FALLBACK_KEY.fullmatch(key):
            raise ValueError(
                f"palette name {name!r} reads as {key}, which "
                + ("is a built-in palette" if key in builtin else "names an unnamed palette's slot")
                + "; choose another"
            )
        return key

    def _record_synced_palette(self, ctrl_name: str, slot: int, name: str) -> None:
        """Record a palette as synced on one controller, moving its name.

        The controller's other slots with the same name are forgotten, so
        a name means one palette per controller.
        """
        identity = self.identity_by_ctrl[ctrl_name].key
        key = _palette_key(name) if name else None
        if key is not None:
            for other, held_name in self._synced_palettes.names_for(identity).items():
                if other != slot and _palette_key(held_name) == key:
                    self._synced_palettes.forget(other, [identity])
        self._synced_palettes.mark_synced(slot, name, [identity])

    async def propagate_palette(
        self,
        source_ctrl: str,
        source_id: int,
        *,
        targets: Optional[list[str]] = None,
        slot: Optional[int] = None,
        name: Optional[str] = None,
    ) -> dict:
        """Propagate a custom palette created on one controller to the rest.

        For a palette created by hand in WLED's own `/cpal.htm` UI --
        refreshes `source_ctrl`'s palettes first (this session has no
        other way to know about a palette created outside it), then pushes
        its exact gradient data via `push_palette()`, into the source's own
        slot on every target by default: the point of "propagate" is that
        every controller holds it in the same place. The source is recorded
        as synced too, so the palette has one name everywhere.

        Args:
            source_ctrl: The controller the palette already exists on.
            source_id: Its id there, as WLED's UI shows it.
            targets: Controllers to propagate to. Defaults to every other
                connected controller.
            slot: The slot to use on the targets. Defaults to the source's
                own; pass another only if that slot holds something else
                on a target.
            name: The palette's name (see `push_palette()`). Defaults to
                the source palette's synced name, or none.

        Returns:
            `push_palette()`'s result.

        Raises:
            KeyError: If `source_ctrl` or a target is unknown.
            ValueError: If `source_id` isn't a custom palette on
                `source_ctrl`, or `push_palette()` refuses the name or
                slot.

        See Also:
            - [`push_palette()`][push_palette]: from stops in code.
        """
        if source_ctrl not in self._ctrl:
            raise KeyError(f"Not a controller in this Installation: {source_ctrl!r}.")
        source = self._ctrl[source_ctrl]
        await source.update_palettes()
        try:
            palette = source.palettes[source_id]
        except KeyError:
            palette = None
        if palette is None or palette.kind != "custom":
            raise ValueError(
                f"{source_ctrl}: id {source_id} isn't a custom palette "
                f"(got {None if palette is None else palette.kind!r})."
            )
        source_slot = source.custom_palette_base - source_id
        name = palette.name if name is None else name
        targets = targets if targets is not None else [n for n in self._ctrl if n != source_ctrl]
        result = await self.push_palette(
            source.palettes.gradient(source_id).stops,
            name,
            targets=targets,
            slot=source_slot if slot is None else slot,
        )
        if result["succeeded"]:
            self._record_synced_palette(source_ctrl, source_slot, name)
            await source.update_palettes()
        return result

    def palette_builder(
        self,
        stops: Optional[list[tuple[int, Colors]]] = None,
        *,
        name: str = "",
        targets: Optional[list[str]] = None,
        slot: Optional[int] = None,
    ):
        """Create a live notebook palette editor, this package's `/cpal.htm`.

        A slider per gradient stop paired with a named-color picker (no
        raw RGB entry), with a live preview and a "Push to installation"
        button that writes the result via `push_palette()`. Requires
        `ipywidgets` and `matplotlib` (`pip install wled_conductor[widgets]`).

        Args:
            stops: Initial `(position, Colors member)` pairs. Defaults to
                a two-stop black-to-white gradient.
            name: Initial name for the palette (see `push_palette()`).
            targets: Controllers to push to. Defaults to all.
            slot: The custom-palette slot to push to. Defaults to
                `push_palette()`'s choice.

        Returns:
            A `PaletteBuilder`; display it in a notebook cell.

        Example:
            ```python
            display(inst.palette_builder())
            ```

        See Also:
            - [`push_palette()`][push_palette]: what the push button calls.
        """
        from .palette_builder import PaletteBuilder

        return PaletteBuilder(self, stops, name=name, targets=targets, slot=slot)

    async def revert(self, steps: int = 1):
        """Step every controller back through `state_history`, concurrently.

        Use it to undo your own recent pushes. A revert is itself recorded, so
        a second `revert()` undoes the first. To return to an exact saved
        moment instead, use `Device.snapshot()` and `Device.restore()`.

        Args:
            steps: How many entries back to go.

        Returns:
            Each controller's resulting state dict, in `ctrl` order.

        See Also:
            - [`demo_sync()`][demo_sync]: push, hold, then revert
              automatically.
            - [`replay()`][replay]: bring back any logged look, not just
              recent states.
            - [Queue, sync and history](../concepts/sync.md#history)
        """
        results = await asyncio.gather(*(c.revert(steps) for c in self.ctrl))
        self._log_push("revert", list(self.ctrl))
        return results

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

        See Also:
            - [`sync()`][sync]
            - [`revert()`][revert]
        """
        try:
            await self.sync()
            await asyncio.sleep(seconds)
        finally:
            await self.revert()

    def push_log(self, last: int = 20) -> PushRecords:
        """Return the most recent logged pushes, oldest first.

        Every `sync()` that sends something (including `sync_save()` and
        `demo_sync()`) and every `revert()` is logged, with each
        controller's full resulting state. Use it to find a look you
        pushed earlier, then bring it back with `replay()`. Pushes made
        directly on a `Device` aren't logged.

        Printed, each push is one line numbered the way `replay()`
        counts (`-1` is the newest), with its time, kind, layout and the
        look's effects and palettes by name.

        Args:
            last: How many pushes to return.

        Returns:
            The pushes, a list of `PushRecord`s.

        Warns:
            RuntimeWarning: If unreadable rows were skipped.

        See Also:
            - [`replay()`][replay]: queue a logged look again.
            - [Queue, sync and history](../concepts/sync.md#the-push-log)
        """
        return self._push_log.read(last=last)

    def replay(self, push: Union[int, PushRecord] = -1) -> "Installation":
        """Queue a logged push's look again, on the controllers that took it.

        Nothing is sent until the next `sync()`, so a replayed look can
        be adjusted or saved: `await inst.replay(-3).sync_save("rain")`.
        Use it to recover a look you pushed but never saved, or lost.
        To undo your last few pushes, `revert()` is simpler.

        Each controller gets its logged layout staged again (if it had
        one and it's still registered), then every logged segment's
        appearance and structural fields, and the global `on`, `bri`,
        `transition` and `bs`. Without a registered layout, segment
        bounds and names are queued too, onto the segment ids that exist
        now. A loaded preset or playlist isn't reloaded: its resulting
        state is replayed instead.

        Args:
            push: A record from `push_log()`, or how far back to count:
                `-1` is the newest push, `-2` the one before.

        Returns:
            This installation, for chaining.

        Raises:
            IndexError: If fewer pushes than `push` are logged.
            ValueError: If `push` is a non-negative int, or a logged
                segment id doesn't exist on a controller with no
                registered layout to stage.

        Warns:
            RuntimeWarning: If a controller in the push isn't connected,
                or its firmware version changed since (effect and palette
                ids can differ between versions).

        See Also:
            - [`push_log()`][push_log]: find the push.
            - [`revert()`][revert]: undo recent pushes.
            - [Queue, sync and history](../concepts/sync.md#the-push-log)
        """
        if isinstance(push, int):
            if push >= 0:
                raise ValueError(
                    f"replay({push}): count back from the newest push -- -1 is the "
                    "latest, -2 the one before."
                )
            pushes = self._push_log.read(last=-push)
            if len(pushes) < -push:
                raise IndexError(f"replay({push}): only {len(pushes)} push(es) are logged.")
            record = pushes[0]
        else:
            record = push

        # Check every controller before queuing anything, so a refusal
        # leaves nothing half-staged.
        plan, missing = [], []
        for logged_name, pc in record.controllers.items():
            name = self.ctrl_by_identity_key.get(pc.key)
            if name is None:
                missing.append(logged_name)
                continue
            device = self._ctrl[name]
            layout = self.layouts.get(name, {}).get(pc.layout) if pc.layout else None
            ids = (
                {entry[1].id for entry in layout}
                if layout is not None
                else {s.id for s in device.state.seg or []}
            )
            segs = pc.state.get("seg") or []
            absent = [s.get("id") for s in segs if s.get("id") not in ids]
            if absent:
                where = (
                    f"layout {pc.layout!r}" if layout is not None
                    else "its live segments (no registered layout to stage)"
                )
                raise ValueError(
                    f"replay(): {name} has no segment(s) {absent} in {where} -- "
                    "the push can't be replayed onto it."
                )
            plan.append((name, device, pc, layout is not None, segs))

        for name, device, pc, staged, segs in plan:
            ver = (device.info or {}).get("ver")
            if pc.ver is not None and ver != pc.ver:
                warnings.warn(
                    f"replay(): {name} ran firmware {pc.ver} when this was pushed and "
                    f"runs {ver} now -- effect and palette ids may mean something else.",
                    RuntimeWarning,
                    stacklevel=2,
                )
            if staged:
                self.set_layout(pc.layout, ctrl_name=name, inherit_appearance=False)
            fields = _REPLAY_SEG_FIELDS if staged else _REPLAY_SEG_FIELDS + _REPLAY_GEOMETRY
            for seg in segs:
                device.set_seg_kwargs(
                    seg_id=seg["id"], **{k: seg[k] for k in fields if k in seg}
                )
            device.set_state_kwargs(**{k: pc.state[k] for k in _REPLAY_STATE if k in pc.state})
        self._rebuild_seg_idx()
        if missing:
            warnings.warn(
                f"replay(): {missing} took this push but aren't connected -- "
                "replaying on the rest.",
                RuntimeWarning,
                stacklevel=2,
            )
        return self

    @property
    def _push_log(self) -> PushLog:
        """This installation's push log, named after its config."""
        return PushLog(self.cfg.name or "unnamed", self._push_log_dir)

    def _log_push(self, kind: str, devices: list[Device], save: Optional[dict] = None) -> None:
        """Append a push to the push log.

        Skipped if nothing was sent. The push already happened, so a
        write failure only warns.

        Args:
            kind: `"sync"`, `"sync_save"` or `"revert"`.
            devices: The controllers whose push succeeded.
            save: The saved preset's id and name, for a `sync_save()`.
        """
        if not any(d.post_history and d.post_history[0] for d in devices):
            return
        controllers = {
            d.ctrl_name: PushedController(
                key=d.device_identity.key,
                ver=(d.info or {}).get("ver"),
                layout=d.active_layout,
                command=d.post_history[0] if d.post_history else {},
                state=d.state.todict(),
            )
            for d in devices
        }
        record = PushRecord.new(
            kind, self.curr_layout, self._look_summary(devices), controllers, save=save
        )
        for recorder in list(self._recorders):
            recorder.on_push(record)
        log = self._push_log
        try:
            log.append(record)
        except (OSError, TypeError, ValueError) as e:
            warnings.warn(
                f"The push went through, but logging it in {log.path} failed "
                f"({type(e).__name__}: {e}) -- push_log() won't list it.",
                RuntimeWarning,
                stacklevel=3,
            )

    @staticmethod
    def _look_summary(devices: list[Device]) -> str:
        """Describe the look on some controllers in one line.

        Each distinct effect (with its parameters) and palette across
        their segments, by name, in segment order.

        Args:
            devices: The controllers.

        Returns:
            E.g. `"fx=Rainbow(speed=40, size=200), pal=Lava"`.
        """
        looks: list[str] = []
        for d in devices:
            for seg in d.state.seg or []:
                try:
                    effect = d.fx.from_segment(seg)
                except (TypeError, ValueError, KeyError):
                    effect = None
                fx = repr(effect) if effect is not None else str(seg.fx)
                try:
                    pal = d.palettes[seg.pal].key if d.palettes is not None else seg.pal
                except (KeyError, ValueError, TypeError):
                    pal = seg.pal
                look = f"fx={fx}, pal={pal}"
                if look not in looks:
                    looks.append(look)
        if len(looks) <= 2:
            return " | ".join(looks)
        return " | ".join(looks[:2]) + f" (+{len(looks) - 2} more)"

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

        Use it when controllers were changed elsewhere and you want to build on
        what's live. To inspect differences without replacing the model, use
        `layout_drift()` or `Device.changes_since()`.

        Returns:
            Each controller's refreshed state dict, in `ctrl` order.

        See Also:
            - [`layout_drift()`][layout_drift]
            - [`Device.changes_since()`][Device.changes_since]
        """
        return [c.status_update() for c in self.ctrl]

    def bri(self, val: int) -> "Installation":
        """Queue a master brightness change on every controller.

        Args:
            val: Brightness, 0-255.

        Returns:
            This installation, for chaining.

        See Also:
            - [`seg()`][seg] with `bri=`: per-segment brightness, within the
              master.
        """
        [c.bri(val) for c in self.ctrl]
        return self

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

        Tags are wled_conductor bookkeeping only; nothing is sent to WLED.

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

        See Also:
            - [`add_tag_where()`][add_tag_where]: tag everything a selector
              matches.
            - [`untag()`][untag]
            - [Selecting segments](../concepts/selectors.md#tags)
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

        See Also:
            - [`tag()`][tag]: one segment by name.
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

    def _per_ctrl_targets(
        self, seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd
    ) -> dict[int, list[int]]:
        """Resolve `seg()`-style selectors to segment ids per controller.

        The one path every selector-taking call resolves through, so
        `select()` names exactly what `seg()` and its shorthands queue.
        It raises before anything is queued.

        Args:
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            `{ctrl_index: [segment_id, ...]}`, ids ascending, leaving out
            controllers nothing matched.

        Raises:
            ValueError: If `tag_mode` is invalid, or `seg_id` gives an id
                a controller doesn't have.
            KeyError: If `seg_id` names a segment a controller doesn't
                have.
            TagQuerySyntaxError: If `where_tags` doesn't parse.
        """
        if (
            seg_kwd is not None
            or seg_tags is not None
            or where_tags is not None
            or exclude_kwd is not None
        ):
            targets = self._resolve_selector(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
        else:
            targets = {}
            for cidx, device in enumerate(self.ctrl):
                ids = device._target_seg(seg_id)
                ids = [ids] if isinstance(ids, int) else list(ids)
                missing = sorted(set(ids) - {seg.id for seg in device.state.seg})
                if missing:
                    raise ValueError(f"{device!r} has no segment with id {missing}.")
                targets[cidx] = ids
        return {cidx: sorted(set(ids)) for cidx, ids in targets.items() if ids}

    def select(
        self,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> list[str]:
        """Return the names of the segments a selector matches.

        Takes exactly `seg()`'s selectors and resolves them the same way,
        so it previews what a `seg()`, `eff()`, `pal()`, `primary()` or
        other selector-taking call would change, without queuing
        anything. With `seg_id` alone, which matches by id rather than
        by name, it names the segments at those ids.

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

        Returns:
            The matched segment names, by controller in config order,
            then by segment id. A segment with no name in the active
            layout appears as `"<ctrl>[<id>]"`. Empty when nothing
            matches.

        Raises:
            ValueError: If `tag_mode` is invalid, or `seg_id` gives an id
                a controller doesn't have.
            KeyError: If `seg_id` names a segment a controller doesn't
                have.
            TagQuerySyntaxError: If `where_tags` doesn't parse.

        Example:
            ```python
            inst.select(seg_kwd="post", exclude_kwd="overlay")
            # ['arch_s0_post', 'arch_s1_post']
            ```

        See Also:
            - [`seg()`][seg]: change what it matches.
            - [`names_with_tag()`][names_with_tag]: every segment carrying
              one tag.
            - [Selecting segments](../concepts/selectors.md)
        """
        targets = self._per_ctrl_targets(seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd)
        names = []
        for cidx, ids in sorted(targets.items()):
            device = self.ctrl[cidx]
            by_id = {sid: name for name, sid in device.named_seg_index.items()}
            names.extend(by_id.get(sid, f"{device.ctrl_name}[{sid}]") for sid in ids)
        return names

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

        The general form: any segment field, on any selection. `eff()`,
        `pal()`, `speed()` and `primary()`/`secondary()`/`tertiary()` are
        shorthands for one field; `state()` sets controller-wide fields.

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
            fx (optional): An effect value (see `fx`), resolved on each
                controller, or an effect id. Defaults to unchanged.
            sx (optional): Effect speed, 0-255. Defaults to unchanged.
            ix (optional): Effect intensity, 0-255. Defaults to unchanged.
            pal (optional): A palette value (see `palettes`), resolved on
                each controller, or a palette id. Defaults to unchanged.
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
            ValueError: If `tag_mode` is invalid, or a matched controller
                lacks the effect or a parameter an effect value sets, or
                the palette a palette value names (nothing is queued).
                For a custom palette, the message gives the commands
                that copy it there.
            TagQuerySyntaxError: If `where_tags` doesn't parse.

        Warns:
            RuntimeWarning: If a custom palette value is a different
                gradient on some matched controllers, or the same one
                not synced on all of them; it's still queued, and the
                message gives the commands that make it one synced
                gradient.

        See Also:
            - [`state()`][state]: controller-wide fields.
            - [`Segment`][Segment]: every field, with
              ranges.
            - [Selecting segments](../concepts/selectors.md)
            - [Building looks](../guides/looks.md)
        """
        targets = self._per_ctrl_targets(seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd)
        self._check_palette(kwargs.get("pal"), targets)
        # Resolve effect and palette values on every target first, so a
        # controller that lacks one fails the call before anything is queued.
        per_ctrl = {cidx: self.ctrl[cidx]._resolve_values(kwargs) for cidx in targets}
        for cidx, sid in targets.items():
            self.ctrl[cidx].set_seg_kwargs(sid, **per_ctrl[cidx])
        return self

    def _check_palette(self, palette, targets: dict) -> None:
        """Raise or warn when a custom palette isn't one synced gradient.

        Only the matched controllers count. One lacking the palette
        raises; one holding a different gradient under its name, or the
        same gradient unsynced, warns. Either way the message carries
        the commands that fix it (see `palettes._palette_fix()`).

        Args:
            palette: The `pal` keyword's value; anything but a custom
                palette value is ignored.
            targets: `{ctrl index: segment ids}` the call matched.

        Raises:
            ValueError: If a matched controller lacks the palette.

        Warns:
            RuntimeWarning: If matched controllers hold different
                gradients under its name, or hold it unsynced.
        """
        if not isinstance(palette, Palette) or palette.kind != "custom":
            return
        catalogs = {c.ctrl_name: c.palettes for c in self.ctrl if c.palettes is not None}
        matched = [self.ctrl[i].ctrl_name for i in targets if self.ctrl[i].ctrl_name in catalogs]
        fix = _palette_fix(palette, catalogs, matched)
        if fix is None:
            return
        if fix.missing:
            raise ValueError(fix.message())
        warnings.warn(fix.message(), RuntimeWarning, stacklevel=3)

    def state(self, **kwargs) -> "Installation":
        """Queue top-level state updates on every controller.

        Each keyword is a `State` field (WLED wire key); keys that aren't
        `State` fields are ignored.

        Args:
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

        See Also:
            - [`seg()`][seg]: per-segment fields.
            - [`State`][State]: every field.
        """
        [c.set_state_kwargs(**kwargs) for c in self.ctrl]
        return self

    def eff(
        self,
        effect: Union[Effect, int],
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        """Queue an effect, with its parameters, on the selected segments.

        Shorthand for `seg(fx=...)`, with the same selectors. Use it to
        put an effect in a chain on its own selection; to set it along
        with other fields on one selection, pass it to `seg()`.

        Args:
            effect: An effect value (`inst.fx.Rainbow(speed=40)`),
                resolved on each matched controller, or an effect id.
                Ids differ across firmware versions; a value doesn't.
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.

        Raises:
            ValueError: If a matched controller lacks the effect or a
                parameter the value sets (nothing is queued).

        See Also:
            - [`seg()`][seg]: several fields at once.
            - [`fx`][fx]: the effect classes.
        """
        return self.seg(seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd, fx=effect)

    def pal(
        self,
        val: Union[Palette, int],
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        """Queue a palette change on the selected segments.

        Shorthand for `seg(pal=...)`, with the same selectors.

        Args:
            val: A palette value (`inst.palettes.Lava`), resolved on each
                matched controller, or a palette id. Custom palette ids
                differ across firmware versions; a value doesn't.
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.

        Raises:
            ValueError: If a matched controller doesn't have the palette
                (nothing is queued). For a custom palette, the message
                gives the commands that copy it there.

        Warns:
            RuntimeWarning: As for `seg()`, if a custom palette isn't one
                synced gradient on the matched controllers.

        See Also:
            - [`seg()`][seg]: several fields at once.
            - [`palettes`][palettes]: the palette values.
            - [`push_palette()`][push_palette]: share a custom palette first.
        """
        return self.seg(seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd, pal=val)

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

        Shorthand for `seg(sx=...)`, with the same selectors.

        Args:
            val: Effect speed, 0-255.
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.

        See Also:
            - [`seg()`][seg]: several fields at once.
        """
        return self.seg(seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd, sx=val)

    def _indexed_color(
        self, color: Color, color_idx: int, seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd
    ) -> "Installation":
        """Queue one color slot on the selected segments; see `primary()`."""
        targets = self._per_ctrl_targets(seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd)
        for cidx, sid in targets.items():
            self.ctrl[cidx]._set_indexed_color(color, color_idx, sid)
        return self

    def primary(
        self,
        color: Color,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        """Queue a primary color (slot 0) on the selected segments.

        Sets only that slot, keeping each segment's other colors. Selectors
        work as in `seg()`.

        Use it instead of `seg(col=...)` to change one color and keep the
        segment's others.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.
        """
        return self._indexed_color(color, 0, seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd)

    def secondary(
        self,
        color: Color,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        """Queue a secondary color (slot 1) on the selected segments.

        The background color for most effects. Sets only that slot, keeping each segment's other colors. Selectors
        work as in `seg()`.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.
        """
        return self._indexed_color(color, 1, seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd)

    def tertiary(
        self,
        color: Color,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        """Queue a tertiary color (slot 2) on the selected segments.

        Sets only that slot, keeping each segment's other colors. Selectors
        work as in `seg()`.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).
            seg_kwd: A name substring, or a list matching any of them.
            seg_id: A per-controller segment selector (see `Device`), used
                only when no other selector is given. Defaults to all
                segments.
            seg_tags: Tags to match, per `tag_mode`.
            tag_mode: `"any"` or `"all"`.
            where_tags: A boolean tag expression (see `tag_query`).
            exclude_kwd: Drop names containing this substring.

        Returns:
            This installation, for chaining.
        """
        return self._indexed_color(color, 2, seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd)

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

        Offsets set this way belong to the look: `layout_drift()` lists
        them as info, not drift, unless the layout entry sets its own
        nonzero `of`. Applying a layout resets them, so chain `offsets()`
        after `set_layout()`.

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

        See Also:
            - [Building looks](../guides/looks.md#motion-across-segments)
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

        idx = self._per_ctrl_targets(seg_kwd, seg_id, seg_tags, tag_mode, where_tags, exclude_kwd)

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

    def on(self) -> "Installation":
        """Queue turning every controller on.

        Returns:
            This installation, for chaining.
        """
        [c.on() for c in self.ctrl]
        return self

    def off(self) -> "Installation":
        """Queue turning every controller off.

        Returns:
            This installation, for chaining.
        """
        [c.off() for c in self.ctrl]
        return self

    async def on_sync(self):
        """Turn every controller on now: `on().sync()`.

        Anything else already queued is pushed with it.

        Returns:
            Each controller's `update()` result, as from `sync()`.
        """
        return await self.on().sync()

    async def off_sync(self):
        """Turn every controller off now: `off().sync()`.

        Anything else already queued is pushed with it.

        Returns:
            Each controller's `update()` result, as from `sync()`.
        """
        return await self.off().sync()
