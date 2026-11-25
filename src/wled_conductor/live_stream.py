"""Streaming a live view: every controller's feed, drawn as it changes.

`LiveFeed` keeps one controller's WebSocket open, holding its latest
live frame and the state WLED pushes whenever something changes, so a
stream never polls `/json`. `ViewStream` (from
`Installation.stream_view()`) runs a feed per controller in a view and
redraws at a capped rate, recoloring the dots in place and redrawing
segment labels only when segments change. `ViewStream.record()` (for a
fixed time) and `ViewStream.start_recording()` (until stopped) write
what it streams to disk (see `wled_conductor.recording`).

WLED sends its live feed to one client at a time, and the last client
to ask keeps it: another client (an open Peek in the WLED app) takes it
over for good, even after it closes. A feed with no frame for
`stall_after` seconds is reported as stalled; `reclaim()` asks for the
feed again, which takes it back from the other client.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Union

import aiohttp

from .live_view import LiveFrame, View, ViewCapture, _figure_size, _plot_bounds, _view_positions, _ViewPlot
from .models import State
from .recording import Recorder, Recording
from .recording import record as _record
from .recording import start_recording as _start_recording
from .runs import Run

if TYPE_CHECKING:
    from .device import Device

logger = logging.getLogger(__name__)


class LiveFeed:
    """One controller's live feed over a long-lived WebSocket."""

    def __init__(self, device: "Device", *, stall_after: float = 2.0):
        """Set up a feed; `start()` connects.

        Args:
            device: The controller.
            stall_after: Seconds without a frame before the feed counts
                as stalled.
        """
        self.device = device
        """The controller."""
        self.stall_after = stall_after
        """Seconds without a frame before `stalled` is true."""
        self.frame: Optional[LiveFrame] = None
        """The latest frame, or `None` before the first."""
        self.frame_count = 0
        """Frames received since `start()`."""
        self.state: Optional[dict] = None
        """The latest state WLED pushed (`/json/state` shape), or `None`."""
        self.state_count = 0
        """State messages received since `start()`."""
        self.error: Optional[BaseException] = None
        """Why the feed ended, if it ended on an error."""
        # Recorders and servers: told of every frame and state as it arrives.
        self._sinks: set = set()
        # Sinks that have raised: logged once each, and still called.
        self._failed: set[int] = set()
        self._ws = None
        self._task: Optional[asyncio.Task] = None
        self._last_frame_at = 0.0
        self._started_at = 0.0

    @property
    def running(self) -> bool:
        """Whether the feed's connection is open."""
        return self._task is not None and not self._task.done()

    @property
    def quiet_for(self) -> float:
        """Seconds since the last frame (or since connecting, before the first)."""
        return time.monotonic() - (self._last_frame_at or self._started_at)

    @property
    def stalled(self) -> bool:
        """Whether a running feed has gone `stall_after` seconds with no frame.

        The usual cause is another client taking the feed; see
        `reclaim()`.
        """
        if not self.running:
            return False
        return self.quiet_for > self.stall_after

    def start(self) -> asyncio.Task:
        """Connect and start receiving, in the background.

        Returns:
            The receiving task.
        """
        if not self.running:
            self.error = None
            self._started_at = time.monotonic()
            self._last_frame_at = 0.0
            self._task = asyncio.ensure_future(self._run())
        return self._task

    async def reclaim(self) -> None:
        """Ask for the live feed again, taking it back from another client.

        Reconnects if the feed had ended.
        """
        if self.running and self._ws is not None:
            await self._ws.send_json({"lv": True})
            self._started_at = time.monotonic()
            self._last_frame_at = 0.0
        else:
            self.start()

    async def stop(self) -> None:
        """Stop the feed and close the connection."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def _tell(self, method: str, value) -> None:
        """Hand a frame or state to every sink; one that raises can't end the feed."""
        for sink in list(self._sinks):
            try:
                getattr(sink, method)(self.device.ctrl_name, value)
            except Exception:
                if id(sink) not in self._failed:
                    self._failed.add(id(sink))
                    logger.exception("%s: live feed: %s.%s() failed", self.device.ctrl_name, type(sink).__name__, method)

    async def _run(self) -> None:
        """Receive frames and state pushes until stopped or disconnected."""
        led_count = self.device._led_count()
        try:
            async with self.device._live_socket() as ws:
                self._ws = ws
                await ws.send_json({"lv": True})
                while True:
                    msg = await ws.receive()
                    if msg.type == aiohttp.WSMsgType.BINARY and msg.data[:1] == b"L":
                        self.frame = LiveFrame.parse(msg.data, led_count)
                        self.frame_count += 1
                        self._last_frame_at = time.monotonic()
                        self._tell("on_frame", self.frame)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        data = json.loads(msg.data)
                        if isinstance(data, dict) and isinstance(data.get("state"), dict):
                            self.state = data["state"]
                            self.state_count += 1
                            self._tell("on_state", self.state)
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        raise ConnectionError(f"{self.device.ip}: the WebSocket closed")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.error = e
        finally:
            self._ws = None


class ViewStream:
    """A view drawn live: one feed per controller, redrawn as it changes.

    Create it with `Installation.stream_view()`; display it in a notebook
    cell for a figure that keeps updating, with "Stop" and "Reclaim feed"
    buttons and a status line (frames per second per controller, and any
    stalled feed). `capture()` returns the latest `ViewCapture` without
    any display, for scripts.
    """

    def __init__(
        self,
        installation,
        name: str,
        view: View,
        runs: dict[str, Run],
        ctrls: list[str],
        *,
        fps: float = 10.0,
        stall_after: float = 2.0,
        labels: bool = True,
        size: float = 12.0,
    ):
        """Set up the feeds; `start()` connects them.

        Args:
            installation: The installation that owns the controllers.
            name: The view's name.
            view: The view.
            runs: Every run the view binds, by id.
            ctrls: The controllers to stream.
            fps: The most redraws per second.
            stall_after: Seconds without a frame before a feed counts
                as stalled.
            labels: Whether to draw segment names.
            size: The marker area of a sampled LED, in points squared.
        """
        self._installation = installation
        self.name = name
        """The view's name."""
        self.view = view
        """The view being streamed."""
        self.runs = runs
        """Every run the view binds, by id."""
        self.ctrls = list(ctrls)
        """The controllers streamed."""
        self.feeds: dict[str, LiveFeed] = {}
        """`{ctrl_name: LiveFeed}`, once started.

        The installation's own feeds, shared with every other stream,
        server and recording of it (see `Installation.stream_view()`).
        """
        self.stall_after = stall_after
        """Seconds without a frame before a feed counts as stalled."""
        self.fps = fps
        """The most redraws per second."""
        self.labels = labels
        self.size = size
        self.status = ""
        """The status line: per-controller frame rates, stalls and errors."""
        self._render_task: Optional[asyncio.Task] = None
        self._plot: Optional[_ViewPlot] = None
        self._widget = None
        self._seen: dict[str, tuple[int, int]] = {}
        self._rate_mark: tuple[float, dict[str, int]] = (time.monotonic(), {})
        # Recordings in progress; each adds and removes itself.
        self._recorders: set[Recorder] = set()
        self.rates: dict[str, float] = {}
        """`{ctrl_name: frames per second}` over the last whole second."""
        self._active = False

    @property
    def running(self) -> bool:
        """Whether the stream is started and not yet stopped."""
        return self._active

    def start(self) -> "ViewStream":
        """Connect every feed, or share the installation's open ones.

        Returns:
            This stream, for chaining.
        """
        if not self._active:
            self.feeds = {c: self._installation._acquire_feed(c) for c in self.ctrls}
            self._active = True
        return self

    async def stop(self) -> None:
        """Stop drawing and close every feed.

        A recording still open (from `start_recording()`) is written
        first.
        """
        for recorder in list(self._recorders):
            try:
                await recorder.stop()
            except Exception:
                logger.exception("stopping the stream: writing %s failed", recorder.path)
        if self._render_task is not None:
            self._render_task.cancel()
            self._render_task = None
        if self._active:
            self._active = False
            await asyncio.gather(*(self._installation._release_feed(c) for c in self.feeds))
        self._update_status()

    def stalled(self, ctrl: str) -> bool:
        """Return whether a controller's feed has gone `stall_after` seconds with no frame.

        Args:
            ctrl: The controller.

        Returns:
            Whether it's stalled; `False` for a feed that isn't running.
        """
        feed = self.feeds.get(ctrl)
        return feed is not None and feed.running and feed.quiet_for > self.stall_after

    async def reclaim(self) -> None:
        """Ask every stalled or ended feed for the live feed again."""
        if not self._active:
            return
        await asyncio.gather(*(
            f.reclaim() for c, f in self.feeds.items() if self.stalled(c) or not f.running
        ))

    async def wait_for_frames(self, timeout: float = 3.0) -> None:
        """Wait until every feed has a frame and a state.

        Args:
            timeout: Seconds to wait.

        Raises:
            LiveFeedTimeout: If a feed has none by then.
        """
        from .live_view import LiveFeedTimeout

        deadline = time.monotonic() + timeout
        while any(f.frame is None or f.state is None for f in self.feeds.values()):
            if time.monotonic() > deadline:
                missing = sorted(c for c, f in self.feeds.items() if f.frame is None or f.state is None)
                raise LiveFeedTimeout(
                    f"no live frame from {missing} within {timeout:g}s. WLED feeds one "
                    "live client at a time; close any WLED UI with Peek open."
                )
            await asyncio.sleep(0.02)

    async def start_recording(
        self,
        *,
        fps: Optional[float] = None,
        label: Optional[str] = None,
        folder: Union[str, Path, None] = None,
    ) -> Recorder:
        """Start recording the stream, until you stop it.

        Like `record()`, but open-ended: it returns as soon as recording
        has started, and `await recorder.stop()` writes the recording.
        While it runs, the recorder reports `elapsed`, `frames` and
        `size`; frames go to disk as they arrive, so a long recording
        doesn't fill memory. Stopping the stream writes a recording
        that's still open.

        Use it to record for as long as something takes; for a fixed
        length, `record()` stops by itself.

        Args:
            fps: The most frames kept per second per controller.
                Defaults to every frame (about 20 a second).
            label: A free-text label stored with it.
            folder: Where the recording's directory goes, as `record()`
                takes it.

        Returns:
            The `Recorder`, already recording.

        Raises:
            LiveFeedTimeout: If a feed has no frame to start from.

        Example:
            ```python
            recorder = await stream.start_recording(label="storm")
            ...  # later
            rec = await recorder.stop()
            ```

        See Also:
            - [`record()`][wled_conductor.live_stream.ViewStream.record]:
              a fixed length.
            - [Live view](../guides/live-view.md#record-it)
        """
        recorder = await _start_recording(
            self, fps=fps, label=label, folder=self._installation._recordings_folder(folder)
        )
        self._update_status()
        return recorder

    async def record(
        self,
        seconds: float,
        *,
        fps: Optional[float] = None,
        label: Optional[str] = None,
        folder: Union[str, Path, None] = None,
    ) -> Recording:
        """Record the stream for a while, with what produced it, to disk.

        Keeps every frame each controller sends (or at most `fps` a
        second), each state WLED pushes and each push the installation
        makes, then writes a recording in `folder` (see
        `wled_conductor.recording`). The stream keeps running, and
        drawing, while it records. Frames are stored as sent: with a
        stride, the LEDs between sampled ones aren't stored.

        Use it on a stream you're watching; from a script,
        `Installation.record_view()` opens and closes one for you.

        Args:
            seconds: How long to record.
            fps: The most frames kept per second per controller.
                Defaults to every frame (about 20 a second).
            label: A free-text label stored with it.
            folder: Where the recording's directory goes: a relative
                path is under the installation's folder, an absolute
                one is used as is. Defaults to the installation's
                folder, `~/.wled_conductor/recordings/<installation>/`.
                Each folder keeps its own index, and `repeat` counts
                the same look's earlier recordings in that folder.

        Returns:
            The recording.

        Raises:
            LiveFeedTimeout: If a feed has no frame to start from.

        Warns:
            RuntimeWarning: For a controller that sent no frames while
                recording (another client may hold its feed), or whose
                frame size changed.

        Example:
            ```python
            rec = await stream.record(10, label="rain")
            rec.frames("t0").shape  # (190, 520, 3)
            ```

        See Also:
            - [`Installation.replay()`][wled_conductor.installation.Installation.replay]:
              bring back the recorded look (`replay(rec.push)`).
            - [Live view](../guides/live-view.md#record-it)
        """
        try:
            return await _record(
                self, seconds, fps=fps, label=label,
                folder=self._installation._recordings_folder(folder),
            )
        finally:
            self._update_status()

    def capture(self) -> ViewCapture:
        """Return the latest frames and segments as a capture.

        Controllers with no frame or state yet are left out.

        Returns:
            The capture; plot it with `ViewCapture.plot()`.
        """
        frames, segments, layouts, names = {}, {}, {}, {}
        for c, feed in self.feeds.items():
            if feed.frame is None or feed.state is None:
                continue
            frames[c] = feed.frame
            segments[c] = State.from_json(feed.state).seg or []
            layouts[c], names[c] = self._installation._live_layout(c, segments[c])
        return ViewCapture(self.name, self.view, self.runs, frames, segments, layouts, names)

    # -- the notebook widget --

    @property
    def widget(self):
        """The notebook widget: the live figure, buttons and status line.

        Built on first use; requires `ipywidgets` and matplotlib. With
        the `ipympl` backend (`%matplotlib widget`) the figure updates in
        place; without it, it's redisplayed, at most twice a second.
        """
        if self._widget is None:
            self._build_widget()
        return self._widget

    def _build_widget(self) -> None:
        """Build the widget and start the redraw loop."""
        import ipywidgets as widgets  # optional dependency, lazy import
        import matplotlib.pyplot as plt

        # The whole view's shape, known before any frame. Narrower than a
        # capture's plot: a live canvas doesn't shrink to fit its cell.
        lo, hi = _plot_bounds(_view_positions(self.view, self.runs))
        with plt.ioff():
            self.fig, ax = plt.subplots(figsize=_figure_size(lo, hi, width=10.0))
        self._ax = ax
        self._interactive = isinstance(self.fig.canvas, widgets.DOMWidget)
        self._plot_output = widgets.Output()
        self._status_label = widgets.Label()
        stop_button = widgets.Button(description="Stop")
        reclaim_button = widgets.Button(description="Reclaim feed")
        stop_button.on_click(lambda _b: asyncio.ensure_future(self.stop()))
        reclaim_button.on_click(lambda _b: asyncio.ensure_future(self.reclaim()))
        canvas = self.fig.canvas if self._interactive else self._plot_output
        self._widget = widgets.VBox([canvas, widgets.HBox([stop_button, reclaim_button]), self._status_label])
        self._render_task = asyncio.ensure_future(self._render_loop())

    async def _render_loop(self) -> None:
        """Redraw when a feed has something new, at most `fps` times a second."""
        fps = self.fps if self._interactive else min(self.fps, 2.0)
        while True:
            try:
                self.render()
            except Exception as e:  # keep streaming; show it instead of dropping the task
                self.status = f"error drawing: {e}"
                self._status_label.value = self.status
            await asyncio.sleep(1 / fps)

    def render(self) -> bool:
        """Draw anything new since the last call.

        Returns:
            Whether anything was redrawn.
        """
        self._update_status()
        if self._widget is None:
            return False
        seen = {c: (f.frame_count, f.state_count) for c, f in self.feeds.items()}
        if seen == self._seen:
            return False
        capture = self.capture()
        if not capture.frames:
            return False
        if self._plot is None:
            self._plot = _ViewPlot(capture, self._ax, labels=self.labels, size=self.size)
        else:
            self._plot.update_colors(capture)
            if any(seen[c][1] != self._seen.get(c, (0, 0))[1] for c in seen):
                self._plot.update_overlay(capture)
        self._seen = seen
        if self._interactive:
            self.fig.canvas.draw_idle()
        else:
            from IPython.display import display

            self._plot_output.clear_output(wait=True)
            with self._plot_output:
                display(self.fig)
        return True

    def _update_status(self) -> None:
        """Refresh `status`: each feed's frame rate, stall or error."""
        now = time.monotonic()
        then, counts = self._rate_mark
        if now - then >= 1.0:
            self.rates = {c: (f.frame_count - counts.get(c, 0)) / (now - then) for c, f in self.feeds.items()}
            self._rate_mark = (now, {c: f.frame_count for c, f in self.feeds.items()})
        parts = []
        for c in self.ctrls:
            feed = self.feeds.get(c)
            if not self._active or feed is None:
                parts.append(f"{c}: stopped")
            elif feed.error is not None:
                parts.append(f"{c}: ended ({feed.error})")
            elif not feed.running:
                parts.append(f"{c}: stopped")
            elif self.stalled(c):
                parts.append(f"{c}: no frames -- another client (an open Peek?) has the feed; Reclaim")
            elif c in self.rates and feed.frame_count:
                parts.append(f"{c}: {self.rates[c]:.0f} frames/s")
            else:
                parts.append(f"{c}: connecting")
        for recorder in self._recorders:
            if recorder._planned is not None:
                parts.append(f"recording, {max(0.0, recorder._planned - recorder.elapsed):.0f} s left")
            else:
                parts.append(f"recording, {recorder.elapsed:.0f} s")
        self.status = "; ".join(parts)
        if self._widget is not None:
            self._status_label.value = self.status

    def _ipython_display_(self) -> None:
        """Render the widget when it's a notebook cell's last expression."""
        from IPython.display import display

        display(self.widget)
