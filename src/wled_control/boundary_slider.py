"""Live ipywidgets.IntSlider bound to Device.illuminate_index -- roadmap
item 3's third segment-boundary-location approach (after ruler_sweep and
bisect_boundary in installation.py), best suited to free-form browsing
rather than either's more structured search.

Optional dependency: requires ipywidgets (``pip install
wled_control[widgets]``). Imported lazily by
``Installation.boundary_slider()`` so importing wled_control itself never
requires ipywidgets to be installed -- same pattern as
``LEDUtils.show_tints``'s lazy matplotlib import.
"""

from __future__ import annotations

import asyncio
from typing import Optional

from .colors import Color, Colors


class BoundarySlider:
    """Wraps an ipywidgets.IntSlider (plus a label box, mark/restore
    buttons, and a status Output) bound to one controller's segment.
    Construct via ``Installation.boundary_slider(...)`` rather than
    directly -- it needs a live Installation to resolve the controller and
    to record marks through the same ``mark_boundary()`` every other
    roadmap-item-3 tool uses.

    Unlike ruler_sweep/bisect_boundary, this does NOT auto-revert when
    done -- there's no natural end point for a widget sitting in a
    notebook cell waiting for more interaction. Call ``.restore()`` (or
    click the "Restore original" button) when you're finished scrubbing --
    this brings back whatever the segment's exact state was at
    construction time (an effect, a different color, off, ...), not just
    black, confirmed against real hardware 2026-08-15 that always
    reverting to black regardless of what was there before was confusing
    to work with. None of this widget's own illuminate calls are recorded
    onto the device's undo history (``state_history``), so
    ``Installation.revert()``/``Device.revert()`` afterward see straight
    through to whatever was current before the slider was constructed,
    same as if it had never been opened.

        display(install.boundary_slider("t0", seg_id=0))
        # drag the slider, watch the lit pixel move; type a label and
        # click "Mark boundary here" to record the current position;
        # click "Restore original" (or call .restore()) when done
    """

    def __init__(
        self,
        installation,
        ctr_name: str,
        seg_id: int = 0,
        *,
        start: int = 0,
        stop: Optional[int] = None,
        color: Optional[Color] = None,
        label: str = "",
    ):
        import ipywidgets as widgets  # optional dependency, lazy import

        self._installation = installation
        self._ctr_name = ctr_name
        self._seg_id = seg_id
        self._device = installation._ctrl[ctr_name]
        self._color = color if color is not None else Colors.WHITE.value
        stop = stop if stop is not None else self._device.state.seg[seg_id].len
        if start >= stop:
            raise ValueError(f"empty range: start={start} >= stop={stop}")
        self._last_task: Optional["asyncio.Task"] = None
        self._prev_idx: Optional[int] = None
        # Captured before the first illumination below -- whatever the
        # segment's exact state is right now (an effect, a different
        # color, off, ...) is what .restore() brings back later.
        self._snapshot = self._device.snapshot()

        self.slider = widgets.IntSlider(
            min=start,
            max=stop - 1,
            value=start,
            description="pixel",
            continuous_update=False,  # don't flood the device mid-drag
        )
        self.label_box = widgets.Text(value=label, description="label")
        self.mark_button = widgets.Button(description="Mark boundary here")
        self.restore_button = widgets.Button(description="Restore original")
        self.output = widgets.Output()

        self.slider.observe(self._on_slider_change, names="value")
        self.mark_button.on_click(self._on_mark_click)
        self.restore_button.on_click(lambda _btn: self.restore())

        self.widget = widgets.VBox(
            [
                self.slider,
                widgets.HBox([self.label_box, self.mark_button, self.restore_button]),
                self.output,
            ]
        )

        self._schedule(self._illuminate(start))

    def _schedule(self, coro) -> "asyncio.Task":
        """Fire-and-forget a coroutine onto the notebook kernel's already-
        running event loop -- ipywidgets callbacks are synchronous, so
        there's no ``await`` point available to run ``Device.update()``
        from directly. Standard pattern for combining ipywidgets with
        asyncio in Jupyter (ipykernel keeps a loop running between cells);
        tests can ``await`` the returned task directly since pytest-asyncio
        also runs each test on a live loop."""
        self._last_task = asyncio.ensure_future(coro)
        return self._last_task

    async def _illuminate(self, idx: int) -> None:
        try:
            if self._prev_idx is not None and self._prev_idx != idx:
                await self._device.illuminate_index(
                    self._prev_idx, Colors.BLACK.value, seg_id=self._seg_id
                ).update(record_history=False)
            await self._device.illuminate_index(
                idx, self._color, seg_id=self._seg_id
            ).update(record_history=False)
            self._prev_idx = idx
        except Exception as e:  # surface in the widget, not a silently-dropped task exception
            with self.output:
                print(f"{self._ctr_name}[{self._seg_id}] error illuminating idx={idx}: {e}")

    def _on_slider_change(self, change) -> None:
        self._schedule(self._illuminate(change["new"]))

    def _on_mark_click(self, _btn) -> None:
        label = self.label_box.value.strip()
        if not label:
            with self.output:
                print("enter a label before marking")
            return
        self._schedule(self._mark(label, self.slider.value))

    async def _mark(self, label: str, idx: int) -> None:
        # mark_boundary() may need to fetch bus config (Device.fetch_buses(),
        # a network call) the first time it resolves this controller's
        # physical bus -- routed through _schedule() like _illuminate(),
        # since ipywidgets button callbacks are synchronous.
        try:
            await self._installation.mark_boundary(
                self._ctr_name, label, idx, seg_id=self._seg_id
            )
            with self.output:
                print(f"{self._ctr_name}[{self._seg_id}] marked {label!r} = {idx}")
        except Exception as e:
            with self.output:
                print(f"{self._ctr_name}[{self._seg_id}] error marking {label!r}: {e}")

    def restore(self) -> "asyncio.Task":
        """Restore the segment to exactly the state it was in when this
        slider was constructed -- call when done scrubbing, since this
        widget doesn't auto-revert the way ruler_sweep/bisect_boundary do.
        Doesn't touch the device's undo history (``state_history``)."""
        self._prev_idx = None
        return self._schedule(self._device.restore(self._snapshot))

    def _ipython_display_(self) -> None:
        """Lets ``install.boundary_slider(...)`` alone as a cell's last
        expression auto-render, matching normal ipywidgets ergonomics."""
        from IPython.display import display

        display(self.widget)
