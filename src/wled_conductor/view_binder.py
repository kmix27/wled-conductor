"""Binding a drawing to runs with the lights on: the binder and its widget.

`ViewBinder` holds a binding (`ViewBinding`) and the chase that lights
the run being bound, with no UI; whatever shows it (the notebook widget
here, or a page) drives it and listens for changes. `BinderWidget` is
the notebook UI. It needs `ipywidgets` and matplotlib
(`pip install wled_conductor[widgets]`), imported lazily, so the binder
itself doesn't. Clicking on the widget's drawing needs the `ipympl`
backend (`%matplotlib widget`); without it, bind by line number instead.
"""

from __future__ import annotations

import asyncio
import copy
import html
import logging
import re
import time
import warnings
from typing import Callable, Optional

from .live_view import Drawing, Stroke, ViewBinding
from .runs import Run, bus_label

logger = logging.getLogger(__name__)

CHASE_PASS = 2.5
"""Seconds one pass of the chase takes along a run, whatever its length.

Long enough that a short run's head rests on each LED for a few frames.
"""
CHASE_REST = 0.4
"""Seconds the run stays dim between passes."""

_DIM = (60, 30, 0)
_HEAD = (255, 255, 255)
_START = (0, 200, 0)
_CUT_A = (255, 110, 0)
_CUT_B = (0, 110, 255)
_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
_BUS_EDGES = ("bus_start", "bus_end")
_FREE = "#888888"
_BOUND = "#3fb950"


class BindingChanged(ValueError):
    """An action was made on a binding step that's no longer current.

    Raised when the `step` an action was made on is behind the
    binder's, so a click meant for one run can't bind the next (another
    tab, or a click that landed just after the run moved on).
    """


class ViewBinder:
    """Light each run in turn and bind it to the line it lights up.

    Holds the binding (`binding`) and the chase, with no UI of its own:
    `Installation.bind_view()` makes one and shows it in the browser
    page, or in a notebook widget (`BinderWidget`). For each run, the
    binder sends a chase along it on the hardware (over UDP realtime,
    see `Device.send_realtime()`, so the running look is untouched)
    until it's bound or skipped: a pass every `CHASE_PASS` seconds, its
    first LED green. The lights go back to normal when every run is
    done, on `stop()`, after `idle_stop` seconds with no binding change,
    on `close()`, or within 2 seconds if the kernel stops.

    A run that lights two lines has a boundary that isn't marked:
    `show_cut()` lights where a cut would fall, and `split()` makes the
    two runs. The new boundaries are held in the binder and written to
    the boundary store only by `save()`, with the view.

    Every change to the binding moves `step` on and tells the listeners
    (`add_listener()`). Actions take the `step` they were made on and
    refuse with `BindingChanged` when it's out of date.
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
        kept: list[Stroke] = (),
    ):
        """Start binding, and light the first run.

        Args:
            installation: The installation that owns the controllers.
            name: The view's name in `cfg.views`.
            drawing: The lines to bind.
            runs: The runs to bind, in order.
            chase_hz: Chase frames per second.
            idle_stop: Seconds the chase runs with no binding, skip or
                undo before it stops by itself.
            kept: Strokes already placed, saved with the view as they
                are (see `ViewBinding`).
        """
        self._installation = installation
        self.name = name
        """The view's name in `cfg.views`."""
        self.binding = ViewBinding(drawing, runs, kept=kept)
        """The binding state; see `ViewBinding`."""
        self.step = 0
        """How many changes the binding has had; see `BindingChanged`."""
        self.message = ""
        """The binder's last report: idle stop, done, saved, an error."""
        self.saved_step: Optional[int] = None
        """The `step` the view was last saved at; `None` before any save."""
        self.url: Optional[str] = None
        """The page binding with it, if any; see `Installation.bind_view()`."""
        self.chase_hz = chase_hz
        """Chase frames per second."""
        self.idle_stop = idle_stop
        """Seconds with no binding change before the chase stops by itself."""
        self._last_change = time.monotonic()
        self._paused = False
        self._closed = False
        self._chase_task: Optional[asyncio.Task] = None
        self._lit_ctrl: Optional[str] = None
        self._last_task: Optional[asyncio.Task] = None
        self._listeners: list[Callable[["ViewBinder"], None]] = []
        self.cut: Optional[int] = None
        """The cut `show_cut()` is lighting: the second piece's first LED."""
        # Boundary changes from split(), not yet saved:
        # {ctrl: {bus_key: (BusIdentity, {label: {"local", "global"}})}}.
        self._edits: dict[str, dict[str, tuple]] = {}
        # Undo history: "bind" for a bind or skip, a dict for a split.
        self._history: list = []
        self.splits: list[tuple[str, str, str]] = []
        """`(old_run_id, first_id, second_id)` for each split not yet saved."""
        self._refresh()

    # -- state --

    @property
    def lit(self) -> bool:
        """Whether a run is being chased right now."""
        return self._chase_task is not None and not self._chase_task.done()

    @property
    def paused(self) -> bool:
        """Whether `stop()` or an idle stop turned the lights off."""
        return self._paused

    @property
    def closed(self) -> bool:
        """Whether `close()` ended it for good."""
        return self._closed

    def add_listener(self, listener: Callable[["ViewBinder"], None]) -> None:
        """Call a function after every change: binding, lights, message.

        Args:
            listener: Called with this binder. One that raises is logged
                and kept.
        """
        self._listeners.append(listener)

    def remove_listener(self, listener: Callable[["ViewBinder"], None]) -> None:
        """Stop calling a listener added with `add_listener()`.

        Args:
            listener: The listener.
        """
        if listener in self._listeners:
            self._listeners.remove(listener)

    # -- actions --

    def click(self, x: float, y: float, *, step: Optional[int] = None) -> tuple[str, int, int]:
        """Bind the current run to the free line nearest a point.

        The run starts from the line's end nearer the point.

        Args:
            x: The point's x, in drawing coordinates.
            y: The point's y, in drawing coordinates.
            step: The `step` the click was made on; `None` skips the check.

        Returns:
            `(run_id, line, start_end)` of the binding made.

        Raises:
            BindingChanged: If `step` is out of date.
            ValueError: If it's closed, every run is done, or no free
                line is near the point.
        """
        self._check(step)
        if self.binding.current is None:
            raise ValueError("every run is already bound or skipped")
        picked = self.binding.pick(x, y)
        if picked is None:
            raise ValueError("no free line there; click closer to one")
        run_id = self.binding.current.id
        self.bind(*picked)
        return run_id, picked[0], picked[1]

    def bind(self, line: int, start_end: int = 0, *, step: Optional[int] = None) -> None:
        """Bind the current run to a line; the next run lights up.

        Args:
            line: The line's index in the drawing.
            start_end: Which of the line's points the run's first LED
                is at: 0 for the first, 1 for the second.
            step: The `step` the action was made on; `None` skips the check.

        Raises:
            BindingChanged: If `step` is out of date.
            ValueError: If it's closed, or as `ViewBinding.bind()` does.
        """
        self._check(step)
        run = self.binding.current
        self.binding.bind(line, start_end)
        self._history.append("bind")
        logger.info("bind %s: %s -> line %d (starts at its %s point)", self.name, run.id, line,
                    "second" if start_end else "first")
        self._changed()

    def skip(self, *, step: Optional[int] = None) -> None:
        """Leave the current run out of the view; the next run lights up.

        Args:
            step: The `step` the action was made on; `None` skips the check.

        Raises:
            BindingChanged: If `step` is out of date.
            ValueError: If it's closed or every run is done.
        """
        self._check(step)
        run = self.binding.current
        self.binding.skip()
        self._history.append("bind")
        logger.info("bind %s: skipped %s", self.name, run.id)
        self._changed()

    def undo(self, *, step: Optional[int] = None) -> Optional[str]:
        """Undo the last bind, skip or split; that run lights up again.

        Args:
            step: The `step` the action was made on; `None` skips the check.

        Returns:
            The run id undone (for a split, the run that was split), or
            `None` if there was nothing to undo.

        Raises:
            BindingChanged: If `step` is out of date.
            ValueError: If it's closed, or the last action is a split
                that's already saved.
        """
        self._check(step)
        last = self._history[-1] if self._history else "bind"
        if last == "bind":
            if self._history:
                self._history.pop()
            run_id = self.binding.undo()
        else:
            if last["saved"]:
                raise ValueError(
                    f"the split of {last['run']} is saved in the boundary store; "
                    "move or forget its boundaries there to undo it"
                )
            self._history.pop()
            self.binding.runs = last["runs"]
            self._edits = last["edits"]
            self.splits.pop()
            run_id = last["run"]
        if run_id is not None:
            logger.info("bind %s: undid %s", self.name, run_id)
            self._changed()
        return run_id

    def save(self) -> str:
        """Write the view into the config, and to its file if it has one.

        Returns:
            What was saved and where, with the binding's problems; also
            the new `message`.
        """
        inst = self._installation
        cfg = inst.cfg
        notes = self._save_boundaries()
        cfg.views[self.name] = self.binding.view()
        where = "the config"
        if cfg.path is not None:
            inst.save_cfg()
            where = str(cfg.path)
        self.saved_step = self.step
        strokes = len(cfg.views[self.name].strokes)
        logger.info("bind %s: saved view %r (%d strokes) to %s", self.name, self.name, strokes, where)
        self._say(
            f"saved view {self.name!r} ({strokes} strokes) to {where}"
            + "".join(f"\n  {p}" for p in [*notes, *self.binding.problems()])
        )
        return self.message

    def show_cut(self, index: Optional[int]) -> None:
        """Light where a cut of the current run would fall, not the chase.

        The LEDs before `index` light orange and the rest blue, the two
        either side of the cut white, so the cut can be moved until it
        sits where one line meets the other. `None` goes back to the
        chase; so does any change to the binding.

        Args:
            index: The global index of the second piece's first LED,
                inside the current run, or `None`.

        Raises:
            ValueError: If it's closed, every run is done, or `index`
                isn't inside the current run.
        """
        self._check(None)
        if index is not None:
            self._cut_ok(index)
        self.cut = index
        if index is not None and self._paused:
            self._paused = False
        self._last_change = time.monotonic()
        self._refresh()
        self._notify()

    def split(self, index: int, first: str, second: str, *, step: Optional[int] = None) -> None:
        """Split the current run in two at an LED: it lights two lines.

        Marks `<first>_start`/`_end` and `<second>_start`/`_end` around
        the cut on the run's bus, in place of the run's own markers, and
        binds on with the two runs; `first` is current. Held in the
        binder until `save()` writes it to the boundary store with the
        view; `undo()` takes it back until then. Giving `first` the
        run's own name keeps its id, so other views that bind it keep a
        (shorter) run.

        Args:
            index: The global index of the second piece's first LED,
                inside the current run.
            first: The first piece's name (its stem).
            second: The second piece's name.
            step: The `step` the action was made on; `None` skips the check.

        Raises:
            BindingChanged: If `step` is out of date.
            ValueError: If it's closed, every run is done, `index` isn't
                inside the run, a name isn't usable or is already
                another run's on this bus, or the names are the same.
        """
        self._check(step)
        run = self._cut_ok(index)
        for stem in (first, second):
            if not isinstance(stem, str) or not _STEM.fullmatch(stem) or stem == "unnamed":
                raise ValueError(
                    f"{stem!r} isn't a usable run name: up to 40 letters, digits, _ and -, "
                    "starting with a letter or digit"
                )
        if first == second:
            raise ValueError("the two pieces' names must differ")
        inst = self._installation
        bus_key = run.bus.key
        buses = self._boundaries(run.ctrl)
        labels = {k: dict(v) for k, v in buses.get(bus_key, {}).items()}
        lo, hi = run.local_start, run.local_start + run.len
        for label in [
            k for k, v in labels.items()
            if k not in _BUS_EDGES
            and ((k.endswith("_start") and v["local"] == lo) or (k.endswith("_end") and v["local"] == hi - 1))
        ]:
            del labels[label]  # the run's own markers, replaced by the pieces'
        cut = index - run.bus_start
        new = {f"{first}_start": lo, f"{first}_end": cut - 1, f"{second}_start": cut, f"{second}_end": hi - 1}
        taken = sorted(k for k in new if k in labels)
        if taken:
            raise ValueError(
                f"{', '.join(taken)} already mark{'s' if len(taken) == 1 else ''} another run on "
                f"{bus_label(run.bus)}; pick other names"
            )
        for label, local in new.items():
            labels[label] = {"local": local, "global": run.bus_start + local}
        edits = copy.deepcopy(self._edits)
        edits.setdefault(run.ctrl, {})[bus_key] = (run.bus, labels)
        ctrls = list(dict.fromkeys(r.ctrl for r in self.binding.runs))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            runs = inst._runs_now(ctrls, boundaries={c: self._boundaries(c, edits) for c in edits})
        prefix = f"{run.ctrl}.{bus_label(run.bus)}."
        want = {(prefix + first, run.start, index), (prefix + second, index, run.stop)}
        before = {(r.id, r.start, r.stop) for r in self.binding.runs} - {(run.id, run.start, run.stop)}
        after = {(r.id, r.start, r.stop) for r in runs}
        if after != before | want:
            raise ValueError(
                f"splitting there would change other runs too ({sorted(after ^ (before | want))}); "
                "pick other names"
            )
        for w in caught:
            logger.warning("bind %s: %s", self.name, w.message)
        self._history.append({"run": run.id, "runs": self.binding.runs, "edits": self._edits, "saved": False})
        self._edits = edits
        self.binding.runs = runs
        self.splits.append((run.id, prefix + first, prefix + second))
        logger.info("bind %s: split %s at LED %d into %s and %s", self.name, run.id, index, first, second)
        self._changed()

    def stop(self) -> "asyncio.Task":
        """Stop the chase and hand the lights back to WLED at once.

        Binding can go on with the lights off; `resume()` lights the
        current run again.

        Returns:
            The scheduled task that releases the controller.
        """
        self._paused = True
        task = self._halt()
        self._notify()
        return task

    def resume(self) -> None:
        """Light the current run again after `stop()` or an idle stop."""
        if self._closed:
            return
        self._paused = False
        self._last_change = time.monotonic()
        self._refresh()
        self._notify()

    async def close(self, reason: str = "closed") -> None:
        """Stop the chase for good and release the controller.

        `bind_view()` calls it on the binder it replaces, so a binder
        left behind by re-running the cell can't keep a controller in
        realtime mode. The binding so far stays in `binding`; actions
        are refused from now on.

        Args:
            reason: Why, for `message`.
        """
        self._closed = True
        await self._halt()
        self._say(f"{reason}; this binder no longer lights anything")

    # -- inside --

    def _check(self, step: Optional[int]) -> None:
        """Refuse an action on a closed binder or an out-of-date step."""
        if self._closed:
            raise ValueError("this binder is closed")
        if step is not None and step != self.step:
            raise BindingChanged(
                f"the binding changed (step {step} -> {self.step}) before this arrived; "
                "look at the current run and try again"
            )

    def _cut_ok(self, index) -> Run:
        """Return the current run if a cut at `index` is inside it.

        Raises:
            ValueError: If every run is done or the cut isn't inside it.
        """
        run = self.binding.current
        if run is None:
            raise ValueError("every run is already bound or skipped")
        if isinstance(index, bool) or not isinstance(index, int) or not run.start < index < run.stop:
            raise ValueError(
                f"the cut must be inside {run.id}: the second piece's first LED, "
                f"{run.start + 1} to {run.stop - 1}"
            )
        return run

    def _boundaries(self, ctrl: str, edits: Optional[dict] = None) -> dict[str, dict]:
        """Return a controller's boundaries by bus, with unsaved splits."""
        inst = self._installation
        out = inst.boundaries.get_all_buses(inst._identity_for(ctrl))
        for bus_key, (_bus, labels) in (self._edits if edits is None else edits).get(ctrl, {}).items():
            out[bus_key] = labels
        return out

    def _save_boundaries(self) -> list[str]:
        """Write unsaved splits to the boundary store.

        Returns:
            Notes for the save message: views elsewhere that bind a run
            that was split.
        """
        if not self._edits:
            return []
        inst = self._installation
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for ctrl, buses in self._edits.items():
                identity = inst._identity_for(ctrl)
                stored = inst.boundaries.get_all_buses(identity)
                for bus_key, (bus, labels) in buses.items():
                    current = stored.get(bus_key, {})
                    for label in current:
                        if label not in labels:
                            inst.boundaries.forget(identity, bus, label)
                    for label, idx in labels.items():
                        if current.get(label) != idx:
                            inst.boundaries.mark(identity, bus, label, idx["local"], idx["global"])
        for w in caught:
            logger.warning("bind %s: %s", self.name, w.message)
        notes = []
        for old, first, second in self.splits:
            logger.info("bind %s: saved the split of %s into %s and %s", self.name, old, first, second)
            users = sorted(
                n for n, v in inst.cfg.views.items() if n != self.name and any(st.run == old for st in v.strokes)
            )
            if users:
                now = "is now shorter" if first == old else "no longer exists"
                notes.append(f"view(s) {users} bind {old}, which {now} (split into {first} and {second})")
        if self.splits:
            notes.append("layouts made from boundaries (generate_layouts()) don't have the split until regenerated")
        for entry in self._history:
            if isinstance(entry, dict):
                entry["saved"] = True
        self._edits = {}
        self.splits = []
        return notes

    def _changed(self) -> None:
        """Record a binding change: next step, idle clock reset, lights on."""
        self.cut = None
        self.step += 1
        self._last_change = time.monotonic()
        self._refresh()
        self._notify()

    def _refresh(self) -> None:
        """Chase the current run, or stop once every run is done."""
        if self.binding.current is None:
            if self._chase_task is not None:
                self._halt()
            self.message = "every run is bound or skipped; save the view" + "".join(
                f"\n  {p}" for p in self.binding.problems()
            )
        elif not (self._closed or self._paused) and not self.lit:
            self._chase_task = self._schedule(self._chase())

    def _say(self, text: str) -> None:
        """Set `message` and tell the listeners."""
        self.message = text
        self._notify()

    def _notify(self) -> None:
        """Call every listener; one that raises is logged, not fatal."""
        for listener in list(self._listeners):
            try:
                listener(self)
            except Exception:
                logger.exception("bind %s: a listener failed", self.name)

    def _halt(self) -> "asyncio.Task":
        """Cancel the chase and schedule handing the lights back.

        Returns:
            The scheduled task.
        """
        if self._chase_task is not None:
            self._chase_task.cancel()
            self._chase_task = None
        return self._schedule(self._release())

    def _schedule(self, coro) -> "asyncio.Task":
        """Schedule a coroutine on the running event loop.

        Args:
            coro: The coroutine.

        Returns:
            The scheduled task.
        """
        self._last_task = asyncio.ensure_future(coro)
        return self._last_task

    async def _chase(self) -> None:
        """Chase along the current run until every run is done or it idles."""
        chased = None
        since = time.monotonic()
        try:
            while (run := self.binding.current) is not None:
                if time.monotonic() - self._last_change > self.idle_stop:
                    self._paused = True
                    self._chase_task = None
                    logger.info("bind %s: lights stopped after %s idle", self.name, _duration(self.idle_stop))
                    self._say(
                        f"lights stopped after {_duration(self.idle_stop)} idle; "
                        "press \"Light run\" to light the run again"
                    )
                    break
                device = self._installation._ctrl[run.ctrl]
                if self._lit_ctrl not in (None, run.ctrl):
                    await self._release()
                if run.id != chased:
                    logger.debug("bind %s: chasing %s on %s", self.name, run.id, run.ctrl)
                    chased, since = run.id, time.monotonic()
                if self.cut is not None and run.start < self.cut < run.stop:
                    colors = _cut_colors(run, self.cut)
                else:
                    colors = _chase_colors(run, time.monotonic() - since)
                # Recorded first, so a cancel mid-send still releases it.
                self._lit_ctrl = run.ctrl
                await device.send_realtime(colors, timeout=2)
                await asyncio.sleep(1 / self.chase_hz)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("bind %s: lighting %s failed", self.name, chased)
            self._chase_task = None
            self._say(f"error lighting the run: {e}")
            await self._release()
            return
        await self._release()

    async def _release(self) -> None:
        """Hand the lit controller back to WLED."""
        if self._lit_ctrl is None:
            return
        ctrl, self._lit_ctrl = self._lit_ctrl, None
        try:
            await self._installation._ctrl[ctrl].release_realtime()
            logger.debug("bind %s: released %s", self.name, ctrl)
        except Exception as e:
            logger.exception("bind %s: releasing %s failed", self.name, ctrl)
            self._say(f"{ctrl}: error releasing the lights: {e}")

    def __repr__(self) -> str:
        run = self.binding.current
        done = len(self.binding.bound) + len(self.binding.skipped)
        if self._closed:
            state = "closed"
        elif run is None:
            state = "done"
        else:
            state = f"run {done + 1}/{len(self.binding.runs)} {run.id}" + (" lit" if self.lit else "")
        where = f" in {self.url}" if self.url else ""
        return f"<ViewBinder {self.name!r}: {state}{where}>"

    def _repr_html_(self) -> str:
        """Show a link to the page in a notebook cell, and where binding is."""
        text = html.escape(repr(self).strip("<>"))
        if not self.url:
            return f"<code>{text}</code>"
        url = html.escape(self.url, quote=True)
        return f'<code>{text}</code><br>Bind in the page: <a href="{url}" target="_blank">{url}</a>'


class BinderWidget:
    """A notebook widget for a `ViewBinder`: the drawing, buttons and messages.

    Made by `Installation.bind_view(..., widget=True)`. Click the line
    the lit run lights up, near the end the chase starts from, or pick
    its number. "Skip run" leaves a run out, "Undo" steps back, "Save
    view" writes the view into the config (and the config file, when
    there is one), and "Stop lights" stops the chase (it then reads
    "Light run"). It redraws whenever its binder changes, whoever
    changed it.

    Example:
        ```python
        %matplotlib widget
        drawing = Drawing.from_svg("pergola.svg")
        await inst.bind_view("street", drawing, widget=True)
        ```
    """

    def __init__(self, binder: ViewBinder):
        """Build the widget over a binder.

        Args:
            binder: The binder it shows and drives.
        """
        import ipywidgets as widgets  # optional dependency, lazy import
        import matplotlib.pyplot as plt

        self.binder = binder
        """The binder it shows and drives."""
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
        self.skip_button.on_click(lambda _b: self._act(binder.skip))
        self.undo_button.on_click(lambda _b: self._act(binder.undo))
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
        self._shown_message = None
        binder.add_listener(self._update)
        self._update(binder)

    # -- the binder's surface, for a cell --

    @property
    def name(self) -> str:
        """The view's name in `cfg.views`."""
        return self.binder.name

    @property
    def binding(self) -> ViewBinding:
        """The binding state; see `ViewBinding`."""
        return self.binder.binding

    def save(self) -> None:
        """Write the view into the config, and to its file if it has one."""
        self.binder.save()

    def stop(self) -> "asyncio.Task":
        """Stop the chase; see `ViewBinder.stop()`.

        Returns:
            The scheduled task that releases the controller.
        """
        return self.binder.stop()

    def resume(self) -> None:
        """Light the current run again; see `ViewBinder.resume()`."""
        self.binder.resume()

    async def close(self, reason: str = "closed") -> None:
        """Stop the binder for good and disable the widget.

        See `ViewBinder.close()`.

        Args:
            reason: Why, shown in the widget.
        """
        await self.binder.close(reason)

    # -- clicks and buttons --

    def _on_click(self, event) -> None:
        """Bind the current run to the clicked line, from the nearer end."""
        if event.inaxes is not self.ax or event.xdata is None or self.binder.binding.current is None:
            return
        self._act(lambda: self.binder.click(event.xdata, event.ydata))

    def _bind_picked(self, start_end: int) -> None:
        """Bind the current run to the dropdown's line."""
        if self.line_pick.value is None:
            self._say("no free line to bind")
            return
        self._act(lambda: self.binder.bind(self.line_pick.value, start_end))

    def _act(self, change) -> None:
        """Apply a change, showing a refusal under the controls."""
        try:
            change()
        except ValueError as e:
            self._say(str(e))

    def _toggle_lights(self) -> None:
        """Stop the lights, or light the current run again."""
        if self.binder.paused:
            self.binder.resume()
        else:
            self.binder.stop()

    # -- display --

    def _update(self, binder: ViewBinder) -> None:
        """Redraw and refresh the controls after any change to the binder."""
        free = binder.binding.free_lines
        self.line_pick.options = [(str(i), i) for i in free]
        self.line_pick.value = free[0] if free else None
        self.stop_button.description = "Light run" if binder.paused else "Stop lights"
        if binder.closed:
            for control in (
                self.line_pick, self.bind_first, self.bind_second, self.skip_button,
                self.undo_button, self.save_button, self.stop_button,
            ):
                control.disabled = True
        if binder.message != self._shown_message:
            self._shown_message = binder.message
            if binder.message:
                self._say(binder.message)
        self._draw(binder.binding.current)

    def _draw(self, run: Optional[Run]) -> None:
        """Draw the lines: bound ones green and named, free ones numbered."""
        binding = self.binder.binding
        ax = self.ax
        ax.clear()
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])
        line_runs = {line: run_id for run_id, (line, _) in binding.bound.items()}
        for i, ((x0, y0), (x1, y1)) in enumerate(binding.drawing.lines):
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
        done = len(binding.bound) + len(binding.skipped)
        name = self.binder.name
        if run is None:
            ax.set_title(f"{name}: done ({done}/{len(binding.runs)})", fontsize=9)
        else:
            ax.set_title(
                f"{name}: run {done + 1}/{len(binding.runs)}, {run.id} "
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

    def _ipython_display_(self) -> None:
        """Render the widget when it's a notebook cell's last expression."""
        from IPython.display import display

        display(self.widget)


def _chase_colors(run: Run, t: float) -> dict[int, tuple[int, int, int]]:
    """Return one chase frame along a run: dim, a bright head, a green start.

    A pass takes `CHASE_PASS` seconds whatever the run's length, then
    the run rests dim for `CHASE_REST`; the first LED is green
    throughout, so the end the run starts from shows even between
    passes.

    Args:
        run: The run.
        t: Seconds since the run was first lit.

    Returns:
        `{global_index: (r, g, b)}` for every LED of the run.
    """
    colors = {i: _DIM for i in range(run.start, run.stop)}
    phase = t % (CHASE_PASS + CHASE_REST)
    if phase < CHASE_PASS:
        head = run.start + min(run.len - 1, int(phase / CHASE_PASS * run.len))
        for i in range(max(run.start + 1, head - max(1, run.len // 12) + 1), head + 1):
            colors[i] = _HEAD
    colors[run.start] = _START
    return colors


def _cut_colors(run: Run, cut: int) -> dict[int, tuple[int, int, int]]:
    """Return a frame showing a cut: orange, then blue, white at the cut.

    Args:
        run: The run.
        cut: The global index of the second piece's first LED.

    Returns:
        `{global_index: (r, g, b)}` for every LED of the run.
    """
    colors = {i: (_CUT_A if i < cut else _CUT_B) for i in range(run.start, run.stop)}
    colors[cut - 1] = colors[cut] = _HEAD
    return colors


def _duration(seconds: float) -> str:
    """Return a duration for a message, e.g. `"5 min"` or `"30 s"`.

    Args:
        seconds: The duration.

    Returns:
        Minutes from a minute up, else seconds.
    """
    return f"{seconds / 60:g} min" if seconds >= 60 else f"{seconds:g} s"
