"""A notebook slider for finding segment boundaries by eye.

The free-form companion to `Installation.ruler_sweep()` and
`Installation.bisect_boundary()`. Requires `ipywidgets`
(`pip install wled_conductor[widgets]`), imported lazily so wled_conductor
itself doesn't depend on it.
"""

from __future__ import annotations

import asyncio
from typing import Optional

from .colors import Color
from .named_colors import Colors


class BoundarySlider:
    """A slider that lights one pixel of a segment, with mark/restore buttons.

    Create it with `Installation.boundary_slider()`. Drag the slider to
    move the lit pixel, type a label and click "Mark boundary here" to
    record the position with `Installation.mark_boundary()`.

    It doesn't restore the segment automatically: click "Restore
    original" (or call `restore()`) when done, which brings back the
    segment's exact state from construction time. None of its commands
    land on `state_history`.

    Example:
        ```python
        display(inst.boundary_slider("p0", seg_id=0))
        ```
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
        """Build the widget and light the first pixel.

        Args:
            installation: The installation that owns the controller.
            ctr_name: The controller.
            seg_id: The segment to browse.
            start: The slider's lowest segment-local index.
            stop: The index the slider stops before. Defaults to the
                segment length.
            color: The color to light the pixel with. Defaults to white.
            label: The initial boundary label.

        Raises:
            ValueError: If the range is empty.
        """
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
        # Captured before the first illumination; what restore() brings back.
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
        """Schedule a coroutine on the kernel's running event loop.

        ipywidgets callbacks are synchronous, so there's no `await` point
        to run `Device.update()` from. Tests can await the returned task.

        Args:
            coro: The coroutine.

        Returns:
            The scheduled task.
        """
        self._last_task = asyncio.ensure_future(coro)
        return self._last_task

    async def _illuminate(self, idx: int) -> None:
        """Black out the previous pixel and light `idx` (errors print)."""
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
        """Record a boundary (may fetch bus config, hence async)."""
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
        """Restore the segment's exact state from when the slider was built.

        Doesn't touch `state_history`.

        Returns:
            The scheduled restore task.
        """
        self._prev_idx = None
        return self._schedule(self._device.restore(self._snapshot))

    def _ipython_display_(self) -> None:
        """Render the widget when it's a notebook cell's last expression."""
        from IPython.display import display

        display(self.widget)
