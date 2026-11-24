"""A notebook widget that binds a drawing to runs with the lights on.

Requires `ipywidgets` and matplotlib (`pip install wled_conductor[widgets]`),
imported lazily so wled_conductor itself doesn't depend on them. Clicking
on the drawing needs the `ipympl` backend (`%matplotlib widget`); without
it, bind by line number instead.
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from .live_view import Drawing, ViewBinding
from .runs import Run

_DIM = (60, 30, 0)
_HEAD = (255, 255, 255)
_FREE = "#888888"
_BOUND = "#3fb950"


class ViewBinder:
    """Light each run in turn and bind it to the line it lights up.

    Create it with `Installation.bind_view()`. For each run, the widget
    sends a chase along it on the hardware (over UDP realtime, see
    `Device.send_realtime()`, so the running look is untouched) and
    asks for the matching line: click it near the end the chase starts
    from, or pick its number. "Skip run" leaves a run out, "Undo" steps
    back, "Save view" writes the view into the config (and the config
    file, when there is one). The lights go back to normal when every
    run is done, on "Stop lights" (which then reads "Light run" and
    lights the current run again), after a few minutes with no binding,
    when `bind_view()` makes a new binder, or within 2 seconds if the
    kernel stops.

    Example:
        ```python
        %matplotlib widget
        drawing = Drawing.from_svg("house.svg")
        await inst.bind_view("house", drawing)
        ```
    """

    def __init__(
        self,
        installation,
        name: str,
        drawing: Drawing,
        runs: list[Run],
        *,
        chase_hz: float = 12.0,
        idle_stop: float = 300.0,
    ):
        """Build the widget and start lighting the first run.

        Args:
            installation: The installation that owns the controllers.
            name: The view's name in `cfg.views`.
            drawing: The lines to bind.
            runs: The runs to bind, in order.
            chase_hz: Chase frames per second.
            idle_stop: Seconds the chase runs with no binding, skip or
                undo before it stops by itself.
        """
        import ipywidgets as widgets  # optional dependency, lazy import
        import matplotlib.pyplot as plt

        self._installation = installation
        self.name = name
        """The view's name in `cfg.views`."""
        self.binding = ViewBinding(drawing, runs)
        """The binding state; see `ViewBinding`."""
        self._chase_hz = chase_hz
        self._idle_stop = idle_stop
        self._last_change = time.monotonic()
        self._paused = False
        self._closed = False
        self._chase_task: Optional[asyncio.Task] = None
        self._lit_ctrl: Optional[str] = None
        self._last_task: Optional[asyncio.Task] = None
        self.message = ""
        """The last message shown under the controls."""

        with plt.ioff():
            self.fig, self.ax = plt.subplots(figsize=(8, 6))
        self._interactive = isinstance(self.fig.canvas, widgets.DOMWidget)
        self.fig.canvas.mpl_connect("button_press_event", self._on_click)
        self.plot_output = widgets.Output()

        self.line_pick = widgets.Dropdown(description="line", layout=widgets.Layout(width="160px"))
        self.bind_first = widgets.Button(description="Bind: starts at ●")
        self.bind_second = widgets.Button(description="Bind: starts at other end")
        self.skip_button = widgets.Button(description="Skip run")
        self.undo_button = widgets.Button(description="Undo")
        self.save_button = widgets.Button(description="Save view")
        self.stop_button = widgets.Button(description="Stop lights")
        self.output = widgets.Output()

        self.bind_first.on_click(lambda _b: self._bind_picked(0))
        self.bind_second.on_click(lambda _b: self._bind_picked(1))
        self.skip_button.on_click(lambda _b: self._act(self.binding.skip))
        self.undo_button.on_click(lambda _b: self._act(self.binding.undo))
        self.save_button.on_click(lambda _b: self.save())
        self.stop_button.on_click(lambda _b: self._toggle_lights())

        canvas = self.fig.canvas if self._interactive else self.plot_output
        self.widget = widgets.VBox(
            [
                canvas,
                widgets.HBox([self.line_pick, self.bind_first, self.bind_second]),
                widgets.HBox([self.skip_button, self.undo_button, self.save_button, self.stop_button]),
                self.output,
            ]
        )
        self._refresh()

    # -- state changes --

    def _on_click(self, event) -> None:
        """Bind the current run to the clicked line, from the nearer end."""
        if event.inaxes is not self.ax or event.xdata is None or self.binding.current is None:
            return
        picked = self.binding.pick(event.xdata, event.ydata)
        if picked is None:
            self._say("no free line there; click closer to one")
            return
        self._act(lambda: self.binding.bind(*picked))

    def _bind_picked(self, start_end: int) -> None:
        """Bind the current run to the dropdown's line."""
        if self.line_pick.value is None:
            self._say("no free line to bind")
            return
        self._act(lambda: self.binding.bind(self.line_pick.value, start_end))

    def _act(self, change) -> None:
        """Apply a binding change, report errors, and move the lights on."""
        try:
            change()
        except ValueError as e:
            self._say(str(e))
        self._last_change = time.monotonic()
        self._refresh()

    def save(self) -> None:
        """Write the view into the config, and to its file if it has one."""
        cfg = self._installation.cfg
        cfg.views[self.name] = self.binding.view()
        where = "the config"
        if cfg.path is not None:
            self._installation.save_cfg()
            where = str(cfg.path)
        problems = self.binding.problems()
        self._say(
            f"saved view {self.name!r} ({len(cfg.views[self.name].strokes)} strokes) to {where}"
            + ("".join(f"\n  {p}" for p in problems))
        )

    def stop(self) -> "asyncio.Task":
        """Stop the chase and hand the lights back to WLED at once.

        The "Stop lights" button. Binding can go on with the lights off;
        `resume()` (the same button, now "Light run") lights the current
        run again.

        Returns:
            The scheduled task that releases the controller.
        """
        self._paused = True
        self.stop_button.description = "Light run"
        return self._halt()

    def resume(self) -> None:
        """Light the current run again after `stop()` or an idle stop."""
        if self._closed:
            return
        self._paused = False
        self._last_change = time.monotonic()
        self.stop_button.description = "Stop lights"
        self._refresh()

    async def close(self, reason: str = "closed") -> None:
        """Stop the chase for good, release the controller, and disable it.

        `bind_view()` calls it on the binder it replaces, so a widget
        left behind by re-running the cell can't keep a controller in
        realtime mode. The binding so far stays in `binding`.

        Args:
            reason: Why, shown in the widget.
        """
        self._closed = True
        for control in (
            self.line_pick, self.bind_first, self.bind_second, self.skip_button,
            self.undo_button, self.save_button, self.stop_button,
        ):
            control.disabled = True
        await self._halt()
        self._say(f"{reason}; this binder no longer lights anything")

    def _toggle_lights(self) -> None:
        """Stop the lights, or light the current run again."""
        if self._paused:
            self.resume()
        else:
            self.stop()

    def _halt(self) -> "asyncio.Task":
        """Cancel the chase and schedule handing the lights back.

        Returns:
            The scheduled task.
        """
        if self._chase_task is not None:
            self._chase_task.cancel()
            self._chase_task = None
        return self._schedule(self._release())

    # -- display --

    def _refresh(self) -> None:
        """Redraw, refresh the controls, and chase the current run."""
        run = self.binding.current
        free = self.binding.free_lines
        self.line_pick.options = [(str(i), i) for i in free]
        self.line_pick.value = free[0] if free else None
        self._draw(run)
        if run is None:
            if self._chase_task is not None:
                self._halt()
            self._say("every run is bound or skipped; save the view" + "".join(
                f"\n  {p}" for p in self.binding.problems()
            ))
        elif self._closed or self._paused:
            return
        elif self._chase_task is None or self._chase_task.done():
            self._chase_task = self._schedule(self._chase())

    def _draw(self, run: Optional[Run]) -> None:
        """Draw the lines: bound ones green and named, free ones numbered."""
        ax = self.ax
        ax.clear()
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])
        line_runs = {line: run_id for run_id, (line, _) in self.binding.bound.items()}
        for i, ((x0, y0), (x1, y1)) in enumerate(self.binding.drawing.lines):
            if i in line_runs:
                ax.plot([x0, x1], [y0, y1], color=_BOUND, linewidth=2)
                ax.annotate(
                    line_runs[i].split(".", 2)[-1],
                    ((x0 + x1) / 2, (y0 + y1) / 2),
                    fontsize=7,
                    color=_BOUND,
                )
            else:
                ax.plot([x0, x1], [y0, y1], color=_FREE, linewidth=1.5)
                ax.plot([x0], [y0], "o", color=_FREE, markersize=4)
                ax.annotate(str(i), (x0, y0), xytext=(3, 3), textcoords="offset points", fontsize=8)
        done = len(self.binding.bound) + len(self.binding.skipped)
        if run is None:
            ax.set_title(f"{self.name}: done ({done}/{len(self.binding.runs)})", fontsize=9)
        else:
            ax.set_title(
                f"{self.name}: run {done + 1}/{len(self.binding.runs)}, {run.id} "
                f"({run.len} LEDs) is lit.\nClick its line near the end the chase starts from.",
                fontsize=9,
            )
        if self._interactive:
            self.fig.canvas.draw_idle()
        else:
            from IPython.display import display

            self.plot_output.clear_output(wait=True)
            with self.plot_output:
                display(self.fig)

    def _say(self, text: str) -> None:
        """Show a message under the controls."""
        self.message = text
        self.output.clear_output()
        with self.output:
            print(text)

    # -- the lights --

    def _schedule(self, coro) -> "asyncio.Task":
        """Schedule a coroutine on the kernel's running event loop.

        Args:
            coro: The coroutine.

        Returns:
            The scheduled task.
        """
        self._last_task = asyncio.ensure_future(coro)
        return self._last_task

    async def _chase(self) -> None:
        """Chase along the current run until every run is done or it idles."""
        step = 0
        try:
            while (run := self.binding.current) is not None:
                if time.monotonic() - self._last_change > self._idle_stop:
                    self._paused = True
                    self.stop_button.description = "Light run"
                    self._say(
                        f"lights stopped after {_duration(self._idle_stop)} idle; "
                        "press \"Light run\" to light the run again"
                    )
                    break
                device = self._installation._ctrl[run.ctrl]
                if self._lit_ctrl not in (None, run.ctrl):
                    await self._release()
                # One pass along the run in about 1.5 seconds, a short bright head.
                per_frame = max(1, round(run.len / (1.5 * self._chase_hz)))
                head = (step * per_frame) % run.len
                colors = {i: _DIM for i in range(run.start, run.stop)}
                for k in range(max(1, run.len // 12)):
                    if head - k >= 0:
                        colors[run.start + head - k] = _HEAD
                # Recorded first, so a cancel mid-send still releases it.
                self._lit_ctrl = run.ctrl
                await device.send_realtime(colors, timeout=2)
                step += 1
                await asyncio.sleep(1 / self._chase_hz)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # surface in the widget, not a silently-dropped task exception
            self._say(f"error lighting the run: {e}")
            return
        await self._release()

    async def _release(self) -> None:
        """Hand the lit controller back to WLED."""
        if self._lit_ctrl is None:
            return
        ctrl, self._lit_ctrl = self._lit_ctrl, None
        try:
            await self._installation._ctrl[ctrl].release_realtime()
        except Exception as e:
            self._say(f"{ctrl}: error releasing the lights: {e}")

    def _ipython_display_(self) -> None:
        """Render the widget when it's a notebook cell's last expression."""
        from IPython.display import display

        display(self.widget)


def _duration(seconds: float) -> str:
    """Return a duration for a message, e.g. `"5 min"` or `"30 s"`.

    Args:
        seconds: The duration.

    Returns:
        Minutes from a minute up, else seconds.
    """
    return f"{seconds / 60:g} min" if seconds >= 60 else f"{seconds:g} s"
