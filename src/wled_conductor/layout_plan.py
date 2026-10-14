"""Targeted layout authoring from recorded boundaries.

`_generate_segment_records()`/`_generate_basic_layout_records()` are
exhaustive: every recorded boundary becomes exactly one segment, at
maximum granularity. `LayoutPlan` is the other direction -- pick two
points in a controller's global pixel-index space and declare one
named segment between them, spanning or skipping as many recorded
seams as the current creative intent wants. Finding and recording
every usable seam, once, via `ruler_sweep()`/`mark_boundary()`, and
deciding which seams matter for one particular layout are deliberately
separate steps; this is the language for the second one.

A point is one of:

- a literal global pixel index (`int`) -- no boundary data needed, for
  a controller measured by hand instead of the boundary-finding tools;
- a recorded boundary label (`str`), resolved against `bus=`;
- an explicit `(bus_index, label)` pair, for a span whose two ends sit
  on different buses (bus index is ascending `start` order, the same
  convention `_generate_segment_records()` uses for `s0`/`s1`/...).

Every entry is auto-tagged with its name's `stem_tags()`, the same as
`Installation.generate_layouts()` output. `materialize()` writes the
accumulated entries into the live `Installation`'s `ControllerConfig`
and registers the layout for `set_layout()`; persisting them to disk is
a separate, explicit `save_cfg()` call, matching `tag()`/`untag()`'s
`persist=True` split between mutating the model and writing the file.

An end point is exclusive, like `Segment.stop`. A label marks one
pixel, so to include the pixel a `<part>_end` label marks, end the span
at the next part's `_start` label (or a literal index one past it).

Example:
    ```python
    plan = await inst.layout_plan("p0")
    plan.segment("p0_s0_post", start=(0, "bus_start"), end=(0, "beam_start"))
    plan.segment("p0_street_arc", start=(0, "beam_start"),
                 end=(2, "bus_start"), overlay=True, overlay_bm=1)
    plan.materialize("street_arc")
    inst.save_cfg()
    ```
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Union

from wled_conductor.boundary_finder import BusIdentity
from wled_conductor.config import LayoutEntry, stem_tags
from wled_conductor.models import Segment

if TYPE_CHECKING:
    from wled_conductor.installation import Installation

Point = Union[int, str, tuple[int, str]]
"""A span endpoint: a literal global index, a boundary label (needs
`bus=`), or `(bus_index, label)`."""


class LayoutPlan:
    """Accumulates named segments for one controller, by span endpoints.

    Built with `Installation.layout_plan(ctrl_name)`, not directly.
    """

    def __init__(self, installation: "Installation", ctrl_name: str) -> None:
        """Build an empty plan for one controller's buses.

        Args:
            installation: The owning installation.
            ctrl_name: The controller to build a layout for. Its buses
                must already be fetched (`Installation.layout_plan()`
                does this).

        Raises:
            ValueError: If the controller's buses haven't been fetched.
        """
        self._installation = installation
        self._ctrl_name = ctrl_name
        device = installation._ctrl[ctrl_name]
        if device.buses is None:
            raise ValueError(
                f"{ctrl_name!r}: buses not fetched yet -- call `await "
                f"inst.{ctrl_name}.fetch_buses()` before building a "
                "layout plan"
            )
        self._sorted_buses = sorted(device.buses, key=lambda b: b.start)
        self._entries: list[LayoutEntry] = []
        self._next_id = 0

    def _label_global(self, bus_index: int, label: str) -> int:
        """Resolve a recorded boundary label on one bus to a global index."""
        try:
            bus = self._sorted_buses[bus_index]
        except IndexError:
            raise ValueError(
                f"bus index {bus_index} out of range -- {self._ctrl_name!r} "
                f"has {len(self._sorted_buses)} bus(es)"
            ) from None
        identity = self._installation._identity_for(self._ctrl_name)
        bus_key = BusIdentity.from_bus(bus).key
        all_boundaries = self._installation.boundaries.get_all_buses(identity)
        boundaries = all_boundaries.get(bus_key, {})
        if label not in boundaries:
            raise KeyError(
                f"no boundary labeled {label!r} recorded on "
                f"{self._ctrl_name!r} bus {bus_index} "
                f"(have: {sorted(boundaries)})"
            )
        return boundaries[label]["global"]

    def _resolve(self, bus: Optional[int], point: Point) -> int:
        """Resolve one span endpoint to a global pixel index."""
        if isinstance(point, tuple):
            bus_index, label = point
            return self._label_global(bus_index, label)
        if isinstance(point, str):
            if bus is None:
                raise ValueError(
                    f"{point!r} is a boundary label -- pass bus=, or "
                    f"address it as (bus_index, {point!r})"
                )
            return self._label_global(bus, point)
        if isinstance(point, int):
            return point
        raise TypeError(
            f"start/end must be int, a label str, or (bus_index, label): "
            f"got {point!r}"
        )

    def segment(
        self,
        name: str,
        start: Point,
        end: Point,
        *,
        bus: Optional[int] = None,
        tags: Optional[set] = None,
        overlay: bool = False,
        overlay_bm: Optional[int] = None,
        **overrides,
    ) -> "LayoutPlan":
        """Declare one named segment spanning `start` to `end`.

        Args:
            name: The segment's config name.
            start: The span's start point.
            end: The span's end point (exclusive, like `Segment.stop`):
                a label's own pixel is not included.
            bus: Bus index `start`/`end` resolve a bare label against.
                Unused for literal ints or explicit `(bus_index, label)`
                points.
            tags: Tags for the entry, added to the name's
                `stem_tags()`.
            overlay: Also add a `"<name>_overlay"` entry at the identical
                span, tagged `{"overlay"}`, with `bm=overlay_bm`. The
                primary entry is tagged `{"primary"}` in addition to
                `tags`, so the two stay distinguishable by
                `seg_tags=["overlay"]`/exclusion, matching
                `Installation.generate_layouts()`'s convention.
            overlay_bm: Blend mode for the overlay entry. Required if
                `overlay=True`.
            **overrides: Any other `Segment` field (`rev`, `mi`, `grp`,
                `spc`, `of`, `bm`, ...), sent as authored.

        Returns:
            This plan, for chaining.

        Raises:
            ValueError: If the resolved span is empty or backwards, or
                `overlay=True` without `overlay_bm`.
        """
        start_g = self._resolve(bus, start)
        end_g = self._resolve(bus, end)
        if end_g <= start_g:
            raise ValueError(
                f"{name!r}: span must be non-empty and ascending, "
                f"got {start_g}:{end_g}"
            )
        if overlay and overlay_bm is None:
            raise ValueError(f"{name!r}: overlay=True needs overlay_bm")

        entry_tags = set(tags or ())
        primary_tags = stem_tags(name) | entry_tags | ({"primary"} if overlay else set())
        seg = Segment(
            id=self._next_id,
            start=start_g,
            stop=end_g,
            rev=overrides.pop("rev", False),
            mi=overrides.pop("mi", False),
            bm=overrides.pop("bm", 0),
            **overrides,
        )
        self._next_id += 1
        self._entries.append(
            LayoutEntry(name=name, segment=seg, tags=primary_tags)
        )

        if overlay:
            ov_seg = Segment(
                id=self._next_id, start=start_g, stop=end_g,
                rev=seg.rev, mi=seg.mi, bm=overlay_bm,
            )
            self._next_id += 1
            self._entries.append(
                LayoutEntry(
                    name=f"{name}_overlay", segment=ov_seg,
                    tags=stem_tags(f"{name}_overlay") | entry_tags | {"overlay"},
                )
            )
        return self

    def materialize(self, layout_name: str) -> "Installation":
        """Write the accumulated entries into the config and register them.

        The layout goes into the controller's `ControllerConfig` and onto
        `Installation.layouts`, so `set_layout(layout_name)` works right
        away. In-memory only -- call `Installation.save_cfg()` separately
        to persist, the same mutate/persist split as `tag(...,
        persist=True)`.

        Args:
            layout_name: The layout name to write (overwritten if it
                already exists on this controller).

        Returns:
            The installation, for chaining into `save_cfg()`.

        Raises:
            ValueError: If the controller has no entry in
                `Installation.cfg`.

        Warns:
            RuntimeWarning: If the layout exceeds the controller's
                `maxseg`; it's kept in the config but not registered.
        """
        self._installation._put_layouts(
            self._ctrl_name, {layout_name: list(self._entries)}
        )
        return self._installation
