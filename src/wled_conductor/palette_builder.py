"""A notebook builder for custom palettes, from named colors.

The authoring-side companion to `Installation.propagate_palette()`: where
that reads a palette already created by hand in WLED's own `/cpal.htm`
UI, `PaletteBuilder` is this package's own mirror of that UI -- a slider
per gradient stop (position) paired with a named-color picker (no raw RGB
entry), live gradient preview, and a button that pushes the result across
the `Installation` via `Installation.push_palette()`. Requires
`ipywidgets` for the controls and `matplotlib` for the live preview
(`pip install wled_conductor[widgets]` gets both), both imported lazily so
wled_conductor itself doesn't depend on either.
"""

from __future__ import annotations

import asyncio
from typing import Optional

import numpy as np

from .named_colors import Colors
from .palette_sync import build_custom_palette_stops

_COLOR_NAMES = [c.name for c in Colors]


def build_preview_strip(stops: list[tuple[int, Colors]], width: int = 256) -> np.ndarray:
    """Render authored `(position, Colors)` stops as a `(1, width, 3)` strip.

    Linear interpolation between this package's own authored stops -- a
    preview of the input, not a replica of WLED's post-upload 16-anchor
    quantization (`ColorFromPalette()`'s curve). That distinction matters
    for comparing two already-uploaded palettes (the deferred fuzzy-unify
    tool), not for previewing a palette before it's ever been uploaded.
    No `matplotlib` dependency -- the actual plotting is the widget's job
    (`PaletteBuilder._redraw_preview()`), kept separate so this is testable
    without it.

    Args:
        stops: `(position, Colors member)` pairs, as `PaletteBuilder.
            current_stops()` returns.
        width: Strip width in pixels (0-255 mapped onto it).

    Returns:
        A `uint8` RGB strip, shape `(1, width, 3)`.

    Raises:
        ValueError: If `stops` is invalid (see `build_custom_palette_stops()`).
    """
    raw = build_custom_palette_stops(stops)
    strip = np.zeros((1, width, 3), dtype=np.uint8)
    positions = [s[0] for s in raw]
    colors = [s[1:] for s in raw]
    for x in range(width):
        # x is a pixel index (0..width-1); map it onto the real 0-255 stop
        # space before comparing against `positions` (only the same thing
        # when width == 256, which the widget's own default preview uses).
        pos = x * 255 / (width - 1) if width > 1 else 0
        hi = next((i for i, p in enumerate(positions) if p >= pos), len(positions) - 1)
        lo = max(hi - 1, 0)
        if positions[hi] == positions[lo] or pos <= positions[lo]:
            strip[0, x] = colors[hi]
        else:
            t = (pos - positions[lo]) / (positions[hi] - positions[lo])
            strip[0, x] = [
                round(colors[lo][c] + t * (colors[hi][c] - colors[lo][c])) for c in range(3)
            ]
    return strip


class PaletteBuilder:
    """An interactive stop-position-and-named-color custom palette editor.

    Create it with `Installation.palette_builder()`. Add/remove stops,
    drag each stop's position slider and pick a color by name; the
    preview redraws on every change. Click "Push to installation" to
    write the result to every target via `Installation.push_palette()`.

    Example:
        ```python
        display(inst.palette_builder())
        ```
    """

    def __init__(
        self,
        installation,
        stops: Optional[list[tuple[int, Colors]]] = None,
        *,
        name: str = "",
        targets: Optional[list[str]] = None,
        slot: Optional[int] = None,
    ):
        """Build the widget and draw the initial preview.

        Args:
            installation: The installation to push to.
            stops: Initial `(position, Colors member)` pairs. Defaults to
                a two-stop black-to-white gradient.
            name: Initial name for the palette (see
                `Installation.push_palette()`).
            targets: Controllers `push_palette()` writes to. Defaults to
                all, per `push_palette()`.
            slot: The custom-palette slot to push to. Defaults to
                `push_palette()`'s choice.
        """
        import ipywidgets as widgets  # optional dependency, lazy import

        self._widgets = widgets
        self._installation = installation
        self._targets = targets
        self._slot = slot
        self._last_task: Optional["asyncio.Task"] = None

        stops = stops if stops is not None else [(0, Colors.BLACK), (255, Colors.WHITE)]

        self.name_box = widgets.Text(value=name, description="name")
        self.add_button = widgets.Button(description="+ stop")
        self.remove_button = widgets.Button(description="- stop")
        self.push_button = widgets.Button(description="Push to installation")
        self.preview = widgets.Output()
        self.output = widgets.Output()
        self.rows_box = widgets.VBox([])

        self._rows: list[tuple["widgets.IntSlider", "widgets.Combobox"]] = []
        for pos, color in stops:
            self._add_row(pos, color.name)

        self.add_button.on_click(lambda _btn: self._add_row(0, Colors.BLACK.name))
        self.remove_button.on_click(lambda _btn: self._remove_row())
        self.push_button.on_click(self._on_push_click)

        self.widget = widgets.VBox(
            [
                self.name_box,
                self.rows_box,
                widgets.HBox([self.add_button, self.remove_button, self.push_button]),
                self.preview,
                self.output,
            ]
        )
        self._redraw_preview()

    def _add_row(self, position: int, color_name: str) -> None:
        """Append one (position slider, color picker) row and redraw."""
        widgets = self._widgets
        slider = widgets.IntSlider(min=0, max=255, value=position, description="pos")
        combo = widgets.Combobox(
            value=color_name, options=_COLOR_NAMES, description="color", ensure_option=True
        )
        slider.observe(lambda _c: self._redraw_preview(), names="value")
        combo.observe(lambda _c: self._redraw_preview(), names="value")
        self._rows.append((slider, combo))
        self.rows_box.children = [*self.rows_box.children, widgets.HBox([slider, combo])]
        self._redraw_preview()

    def _remove_row(self) -> None:
        """Drop the last row, keeping at least one, and redraw."""
        if len(self._rows) <= 1:
            with self.output:
                print("at least one stop is required")
            return
        self._rows.pop()
        self.rows_box.children = self.rows_box.children[:-1]
        self._redraw_preview()

    def current_stops(self) -> list[tuple[int, "Colors"]]:
        """Return the currently configured `(position, Colors member)` pairs."""
        return [(slider.value, Colors[combo.value]) for slider, combo in self._rows]

    def _redraw_preview(self) -> None:
        """Recompute the gradient and redraw it (errors print, not raise)."""
        self.preview.clear_output(wait=True)
        try:
            strip = build_preview_strip(self.current_stops())
        except (ValueError, KeyError) as e:
            with self.preview:
                print(f"(invalid palette: {e})")
            return
        import matplotlib.pyplot as plt  # local import: optional dependency

        with self.preview:
            fig, ax = plt.subplots(figsize=(6, 0.6))
            ax.imshow(strip, aspect="auto", extent=(0, 255, 0, 1))
            ax.set_yticks([])
            ax.set_xlim(0, 255)
            plt.show()

    def _schedule(self, coro) -> "asyncio.Task":
        """Schedule a coroutine on the kernel's running event loop.

        ipywidgets callbacks are synchronous, so there's no `await` point
        to run `push_palette()` from. Tests can await the returned task.
        """
        self._last_task = asyncio.ensure_future(coro)
        return self._last_task

    def _on_push_click(self, _btn) -> None:
        self._schedule(self._push())

    async def _push(self) -> None:
        try:
            stops = build_custom_palette_stops(self.current_stops())
        except (ValueError, KeyError) as e:
            with self.output:
                print(f"error building palette: {e}")
            return
        try:
            result = await self._installation.push_palette(
                stops, self.name_box.value, targets=self._targets, slot=self._slot
            )
            with self.output:
                print(result)
        except Exception as e:
            with self.output:
                print(f"error pushing palette: {type(e).__name__}: {e}")

    def _ipython_display_(self) -> None:
        """Render the widget when it's a notebook cell's last expression."""
        from IPython.display import display

        display(self.widget)
