"""The browser live view: a local web server streaming a view to its page.

`Installation.serve_view()` starts a `ViewServer` on the kernel's event
loop. It holds each controller's live feed once (the installation's
shared feeds, as `stream_view()` uses) and fans every frame out to
every open tab, so any number of tabs watch without fighting over
WLED's one-client live feed.

A tab opens the page at `/view/<installation>` and a WebSocket at
`/view/<installation>/ws`, which carries:

- a JSON `view` message on connect and again whenever WLED pushes a
  state change or a controller's first frame (or a new stride)
  arrives: the view's strokes and the runs they bind, the bounds a
  plot of it shows, each controller's LED count, stride, live layout
  and last applied layout, and the live segments with their names,
  effect and palette, label positions and edge ticks;
- binary frame messages, one per controller frame: `b"F"`, the
  controller's index in the view message's `controllers`, the stride
  (2 bytes, big-endian), then the frame's RGB bytes as WLED sent them
  (frame pixel `k` is LED `k * stride`);
- a JSON `status` message twice a second: each feed's state and frame
  rate, and the open tabs;
- a JSON `binding` message on connect and after every change to a
  binding in progress (below), or `{"type": "binding", "active":
  false}` when there is none;
- a JSON `edit` message the same way, for an edit in progress (below);
- a JSON `closed` message when the server stops, with the reason (and
  `moved_to`, the newer server's page, when one replaced it).

```json
{"type": "view", "installation": "pergola", "view": "columns",
 "bounds": [[-4.8, -4.8], [84.8, 84.8]],
 "controllers": [{"name": "p0", "led_count": 400, "stride": 1,
   "frame": true, "state": true, "layout": "string",
   "applied": "string"}],
 "runs": {"p0.pin16.post": {"ctrl": 0, "start": 0, "stop": 40}},
 "strokes": [{"run": "p0.pin16.post", "start": [0, 0], "end": [0, 40]}],
 "segments": [{"ctrl": 0, "id": 0, "name": "post", "start": 0,
   "stop": 40, "on": true, "fx": "Rainbow", "pal": "Lava"}],
 "labels": [{"ctrl": 0, "name": "post", "at": [0, 20], "angle": 90}],
 "edges": [[[-1.5, 0], [1.5, 0]]]}
```

A run's LEDs sit at the middles of equal shares of its stroke: LED
`run.start + i` of `n` is at `start + (i + 0.5) / n * (end - start)`.

`GET /view/<installation>` is the page: one static file
(`static/view.html`, package data), plain JavaScript with no build
step. It places each run's LEDs along its stroke, colors them from the
frames (interpolating between sampled LEDs as `LiveFrame.led_colors()`
does), fits the view's bounds to the window, and draws; wheel zooms,
dragging pans, a double-click fits again, and hovering an LED shows
its controller, index, run, segment, effect, palette and color.
`GET /` redirects to it. `POST /view/<installation>/reclaim` asks
every stalled or ended feed for the live feed again.

The page binds a drawing to runs through `POST` endpoints under
`/view/<installation>/bind`, each answering with `{"binding": ...}`,
the binding message: `/bind` starts (`{"name", "svg"` (the SVG text)
or `"lines", "ctrl", "overwrite"}`), `/bind/click` (`{"x", "y",
"step"}`) and `/bind/line` (`{"line", "start_end", "step"}`) bind the
current run, `/bind/skip` and `/bind/undo` (`{"step"}`) step through
the runs, `/bind/lights` (`{"on"}`) stops or restarts the chase,
`/bind/cursor` (`{"index"}`, or `null`) lights where a cut of the
current run would fall, `/bind/split` (`{"index", "first", "second",
"step"}`) splits it in two (see `ViewBinder.split()`), `/bind/save`
writes the view (and any split's boundaries), and `/bind/end` goes
back to watching.
`session` numbers each binding and edit (a new one's `step` starts at 0
again); `step` is the binding step the action was made on: an out-of-date one
is refused with 409 and `"stale": true` (see `BindingChanged`), and an
action the binding refuses (no free line near a click) with 422. While
binding, the page shows the binding instead of a view: the `view`
message carries the strokes bound so far, the bounds of the whole
drawing, and the binding's controllers.

```json
{"type": "binding", "active": true, "name": "street", "session": 3, "step": 1,
 "lines": [[[0, 0], [0, 40]], [[60, 40], [0, 40]]],
 "bound": [{"line": 0, "run": "p0.pin16.post", "start_end": 0}],
 "skipped": [],
 "current": {"run": "p0.pin16.beam", "ctrl": 0, "start": 40,
   "stop": 100, "len": 60, "number": 2, "stem": "beam"},
 "cut": null, "runs": 4, "done": 1, "lit": true, "paused": false, "saved": false,
 "message": "", "problems": ["not bound yet: [...]"]}
```

The page edits a view's strokes (see `ViewEdit`) through `POST`
endpoints under `/view/<installation>/edit`, each answering with
`{"edit": ...}`, the edit message: `/edit` starts (`{"name", "new",
"overwrite"}`; `new` starts from an empty view), `/edit/add`
(`{"start", "end", "run", "step"}`, `run` `null` for a line with no
run, answering with its `index`), `/edit/move` (`{"index", "start"
and/or "end", "step"}`), `/edit/run` (`{"index", "run", "step"}`),
`/edit/reverse` and `/edit/remove` (`{"index", "step"}`), `/edit/undo`
and `/edit/redo` (`{"step"}`) change the draft, `/edit/save` writes its
view, `/edit/bind` binds its lines with no run to the runs not in it
with the lights on (a binding, as above, that keeps the draft's
strokes; editing goes on when it ends), and `/edit/end` goes back to
watching. Steps work as binding's do (`EditChanged`). While editing,
the `view` message carries the draft's strokes, every connected
controller's runs, and bounds that follow the draft. Editing excludes
binding a drawing and recording; `bind_view()` from a notebook drops
a draft, logging it.

```json
{"type": "edit", "active": true, "name": "street", "session": 2, "step": 4,
 "lines": [{"run": "p0.pin16.post", "start": [0, 0], "end": [0, 40]},
           {"run": null, "start": [0, 40], "end": [60, 40]}],
 "free": ["p0.pin16.beam"], "saved": false, "undo": true, "redo": false,
 "message": "", "problems": ["lines with no run, so not in the view: [1]", "..."]}
```

Every request's `Host` must be this machine (an IP address,
`localhost`, or the machine's name), and a request carrying an
`Origin` must come from the page's own origin; anything else is
refused with 403. A request with no `Origin` (not from a browser) is
allowed.
"""

from __future__ import annotations

import asyncio
import importlib.resources
import ipaddress
import json
import logging
import math
import socket
import warnings
import webbrowser
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Optional
from urllib.parse import quote

import numpy as np
from aiohttp import WSCloseCode, WSMsgType, web
from yarl import URL

from .live_stream import ViewStream
from .live_view import (
    Drawing,
    EditChanged,
    LiveFeedTimeout,
    View,
    ViewCapture,
    ViewEdit,
    _plot_bounds,
    _view_positions,
)
from .config import ConfigChangedOnDisk
from .models import State
from .recording import PART, SIDECAR, Recorder, look_of
from .view_binder import BindingChanged

if TYPE_CHECKING:
    from .live_view import LiveFrame
    from .runs import Run
    from .view_binder import ViewBinder

logger = logging.getLogger(__name__)

FIRST_FRAME_TIMEOUT = 3.0
"""Seconds `serve_view()` waits for every controller's first frame."""
STATUS_PERIOD = 0.5
"""Seconds between status messages."""
MAX_BODY = 32 * 1024 * 1024
"""The largest request body accepted, in bytes: room for an SVG with images."""
MAX_LINES = 10_000
"""The most lines a drawing sent from the page may have."""
EMPTY_BOUNDS = ((0.0, 0.0), (100.0, 60.0))
"""The drawing area a new, empty view is edited on, before padding."""
_WILDCARD = {"", "0.0.0.0", "::"}


class ViewServer:
    """A web page streaming one installation's view, for any number of tabs.

    Made by `Installation.serve_view()`; `url` is the page, `stop()`
    closes it. One installation has one server at a time: a newer
    `serve_view()` stops this one.
    """

    def __init__(
        self,
        installation,
        name: str,
        view: "View",
        runs: dict[str, "Run"],
        ctrls: list[str],
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        recordings_root: Optional[Path] = None,
    ):
        """Set up a server; `start()` opens the feeds and starts serving.

        Args:
            installation: The installation that owns the controllers.
            name: The view's name.
            view: The view.
            runs: Every run the view binds, by id.
            ctrls: The controllers to stream.
            host: The address to listen on.
            port: The port to listen on; 0 picks a free one.
            recordings_root: The folder the page records under.
                Defaults to the installation's recordings folder.
        """
        self._installation = installation
        self.name = name
        """The view's name."""
        self.host = host
        """The address it listens on."""
        self.port = port
        """The port it listens on (the one picked, once started)."""
        self.stream = ViewStream(installation, name, view, runs, ctrls)
        """The stream it serves: its feeds, frame rates and stalls."""
        self.url = ""
        """The page's address, once started."""
        self.urls: list[str] = []
        """Every address the page is reachable at: `url`, then the LAN
        address when listening on every interface."""
        self._path = f"/view/{quote(installation.cfg.name or 'unnamed', safe='')}"
        self._runner: Optional[web.AppRunner] = None
        self._tabs: set[_Tab] = set()
        self._index = {c: i for i, c in enumerate(ctrls)}
        self._strides: dict[str, Optional[int]] = {}
        self._view_text = ""
        self._status_task: Optional[asyncio.Task] = None
        self._running = False
        self.recordings_root = Path(recordings_root) if recordings_root is not None else installation._recordings_folder()
        """The folder the page records under; it can't record anywhere else."""
        self._recorder: Optional[Recorder] = None
        self._recording_folder = ""
        self._last: Optional[dict] = None
        self._recording_lock = asyncio.Lock()
        self.binder: Optional["ViewBinder"] = None
        """The binder the page is binding with; `None` while it watches."""
        # What the page watched before binding began: shown again when it ends.
        self._watching: Optional[tuple] = None
        self.editor: Optional[ViewEdit] = None
        """The draft the page is editing; `None` unless it's editing."""
        self._edit_name = ""
        self._edit_message = ""
        # What the page watched before editing began: shown again when it ends.
        self._before_edit: Optional[tuple] = None
        # (binder, edit, before_edit) while binding an edit's lines: editing
        # goes on when that binder closes.
        self._resume_edit: Optional[tuple] = None
        self._kept_runs: dict[str, "Run"] = {}
        # Numbers each binding and edit session, so a tab can tell a new one
        # (whose step starts again at 0) from an old answer.
        self._sessions = 0
        self._binding_session = 0
        self._edit_session = 0
        self._bounds: Optional[list] = None
        self._view_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    # -- public --

    @property
    def running(self) -> bool:
        """Whether it's serving."""
        return self._running

    @property
    def tabs(self) -> int:
        """The number of open tabs."""
        return len(self._tabs)

    @property
    def installation(self) -> str:
        """The served installation's name."""
        return self._installation.cfg.name or "unnamed"

    async def start(self, *, open_browser: bool = False) -> "ViewServer":
        """Open the feeds, wait for first frames, and start serving.

        Args:
            open_browser: Open the page in the default browser.

        Returns:
            This server, for chaining.
        """
        stream = self.stream.start()
        for feed in stream.feeds.values():
            feed._sinks.add(self)
        try:
            await stream.wait_for_frames(FIRST_FRAME_TIMEOUT)
        except LiveFeedTimeout:
            missing = [c for c, f in stream.feeds.items() if f.frame is None]
            logger.warning(
                "serve_view(%s): no live frame yet from %s -- another client (an open "
                "Peek?) may hold the feed; the page can reclaim it",
                self.installation, missing,
            )
        self._strides = {c: f.frame.stride if f.frame is not None else None for c, f in stream.feeds.items()}
        self._view_text = self._build_view()
        try:
            await self._listen()
        except BaseException:
            await self._release()
            raise
        self._running = True
        self._status_task = asyncio.ensure_future(self._status_loop())
        logger.info("serving %s at %s", self.installation, self.url)
        if len(self.urls) > 1:
            logger.info("  also at %s", ", ".join(self.urls[1:]))
        if open_browser:
            await asyncio.to_thread(webbrowser.open, self.url)
        return self

    async def stop(self, reason: str = "the server stopped", *, moved_to: Optional[str] = None) -> None:
        """Stop serving: close every tab, then release the feeds.

        Calling it again does nothing.

        Args:
            reason: What each open tab is told.
            moved_to: A newer server's page, for the tabs to offer.
        """
        if not self._running:
            return
        self._running = False
        if self._status_task is not None:
            self._status_task.cancel()
            self._status_task = None
        self.editor, self._resume_edit = None, None
        binder, self.binder = self.binder, None
        if binder is not None:
            binder.remove_listener(self._on_binder)
            await binder.close(reason)
            if self._installation._binder is binder:
                self._installation._binder = None
        message = {"type": "closed", "reason": reason}
        if moved_to is not None:
            message["moved_to"] = moved_to
        await asyncio.gather(*(tab.close(json.dumps(message)) for tab in list(self._tabs)))
        await self._release()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        logger.info("stopped serving %s (%s)", self.installation, reason)

    def __repr__(self) -> str:
        state = f"serving at {self.url}" if self._running else "stopped"
        return f"<ViewServer {self.installation!r} view {self.name!r}: {state}, {self.tabs} tab(s)>"

    # -- feed sinks: the feeds call these --

    def on_frame(self, ctrl: str, frame: "LiveFrame") -> None:
        """Send a frame to every tab; a new stride also resends the view."""
        if ctrl not in self._index:
            return  # a feed this server has just stopped showing
        if frame.stride != self._strides.get(ctrl):
            self._strides[ctrl] = frame.stride
            self._post_view()
        if self._tabs:
            message = _frame_message(self._index[ctrl], frame)
            for tab in self._tabs:
                tab.post(("frame", ctrl), message)

    def on_state(self, ctrl: str, state: dict) -> None:
        """Resend the view to every tab: segments or layouts may have changed."""
        self._post_view()

    # -- the view message --

    def _post_view(self, force: bool = False) -> None:
        """Rebuild the view message and post it to every tab, if it changed.

        Args:
            force: Post it even if it didn't change.
        """
        text = self._build_view()
        if text == self._view_text and not force:
            return
        self._view_text = text
        for tab in self._tabs:
            tab.post(("view",), text)

    def _build_view(self) -> str:
        """Return the view message (see the module docs) as JSON text."""
        inst = self._installation
        stream = self.stream
        controllers, segments_out, all_segments, layouts, names = [], [], {}, {}, {}
        for ctrl in stream.ctrls:
            feed = stream.feeds.get(ctrl)
            device = inst._ctrl[ctrl]
            state = feed.state if feed is not None else None
            layout = None
            if state is not None:
                segs = State.from_json(dict(state)).seg or []
                all_segments[ctrl] = segs
                layout, names[ctrl] = inst._live_layout(ctrl, segs)
                layouts[ctrl] = layout
                looks = {look["id"]: look for look in look_of(device, state)}
                for seg in segs:
                    if seg.start is None or seg.stop is None or seg.stop <= seg.start:
                        continue
                    look = looks.get(seg.id) or {}
                    segments_out.append({
                        "ctrl": self._index[ctrl],
                        "id": seg.id,
                        "name": names[ctrl].get(seg.id) or seg.n or f"{ctrl} seg {seg.id}",
                        "start": seg.start,
                        "stop": seg.stop,
                        "on": seg.on is not False,
                        "fx": (look.get("fx") or {}).get("name"),
                        "pal": (look.get("pal") or {}).get("name"),
                    })
            controllers.append({
                "name": ctrl,
                "led_count": device._led_count(),
                "stride": self._strides.get(ctrl),
                "frame": feed is not None and feed.frame is not None,
                "state": state is not None,
                "layout": layout,
                "applied": device.active_layout,
            })
        view, runs = stream.view, stream.runs
        if self._bounds is not None:
            bounds = self._bounds
        else:
            lo, hi = _plot_bounds(_view_positions(view, runs))
            bounds = [_point(lo), _point(hi)]
        capture = ViewCapture(self.name, view, runs, {}, all_segments, layouts, names)
        message = {
            "type": "view",
            "installation": self.installation,
            "view": self.name,
            "bounds": bounds,
            "controllers": controllers,
            "runs": {
                rid: {"ctrl": self._index[r.ctrl], "start": r.start, "stop": r.stop}
                for rid, r in runs.items()
                if r.ctrl in self._index
            },
            "strokes": [
                {"run": s.run, "start": list(s.start), "end": list(s.end)}
                for s in view.strokes
                if s.run in runs
            ],
            "segments": segments_out,
            "labels": [
                {"ctrl": self._index[c], "name": n, "at": _point(at), "angle": round(float(angle), 1)}
                for c, n, at, angle in capture.segment_labels()
            ],
            "edges": [[_point(a), _point(b)] for a, b in capture.segment_edges()],
        }
        return json.dumps(message, separators=(",", ":"))

    # -- the status message --

    def _status(self) -> dict:
        """Return the status message: each feed, the open tabs."""
        stream = self.stream
        stream._update_status()
        feeds = {}
        for ctrl in stream.ctrls:
            feed = stream.feeds.get(ctrl)
            if feed is None or (not feed.running and feed.error is None):
                status = "stopped"
            elif feed.error is not None:
                status = "ended"
            elif stream.stalled(ctrl):
                status = "stalled"
            elif feed.frame is None:
                status = "connecting"
            else:
                status = "ok"
            feeds[ctrl] = {
                "status": status,
                "fps": round(stream.rates.get(ctrl, 0.0), 1),
                "error": str(feed.error) if feed is not None and feed.error is not None else None,
            }
        return {
            "type": "status",
            "feeds": feeds,
            "tabs": len(self._tabs),
            "recording": self._progress(),
            "last": self._last,
        }

    async def _status_loop(self) -> None:
        """Send the status to every tab, every `STATUS_PERIOD` seconds."""
        while True:
            try:
                if self._tabs:
                    text = json.dumps(self._status())
                    for tab in self._tabs:
                        tab.post(("status",), text)
            except Exception:
                logger.exception("serve_view(%s): building the status failed", self.installation)
            await asyncio.sleep(STATUS_PERIOD)

    # -- the web app --

    async def _listen(self) -> None:
        """Build the app and start listening; set `port`, `url` and `urls`."""
        app = web.Application(middlewares=[self._check_request], client_max_size=MAX_BODY)
        app.router.add_get("/", self._root)
        app.router.add_get(self._path, self._page)
        app.router.add_get(self._path + "/ws", self._websocket)
        app.router.add_post(self._path + "/reclaim", self._reclaim)
        self._routes(app)
        self._runner = web.AppRunner(app, shutdown_timeout=1.0)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        self.port = self._runner.addresses[0][1]
        local = "127.0.0.1" if self.host in _WILDCARD else self.host
        self.urls = [_page_url(local, self.port, self._path)]
        if self.host in _WILDCARD:
            lan = _lan_address()
            if lan is not None:
                self.urls.append(_page_url(lan, self.port, self._path))
        self.url = self.urls[0]

    def _routes(self, app: web.Application) -> None:
        """Add the recording and binding routes."""
        app.router.add_get(self._path + "/recording", self._recording_info)
        app.router.add_post(self._path + "/recording", self._recording_start)
        app.router.add_post(self._path + "/recording/stop", self._recording_stop)
        bind = self._path + "/bind"
        app.router.add_post(bind, self._bind_start)
        app.router.add_post(bind + "/click", self._bind_click)
        app.router.add_post(bind + "/line", self._bind_line)
        app.router.add_post(bind + "/skip", self._bind_skip)
        app.router.add_post(bind + "/undo", self._bind_undo)
        app.router.add_post(bind + "/lights", self._bind_lights)
        app.router.add_post(bind + "/cursor", self._bind_cursor)
        app.router.add_post(bind + "/split", self._bind_split)
        app.router.add_post(bind + "/save", self._bind_save)
        app.router.add_post(bind + "/end", self._bind_end)
        edit = self._path + "/edit"
        app.router.add_post(edit, self._edit_start)
        for action in ("add", "move", "run", "reverse", "remove", "undo", "redo"):
            app.router.add_post(f"{edit}/{action}", getattr(self, f"_edit_{action}"))
        app.router.add_post(edit + "/save", self._edit_save)
        app.router.add_post(edit + "/bind", self._edit_bind)
        app.router.add_post(edit + "/end", self._edit_end)

    # -- recording from the page --

    def _progress(self) -> Optional[dict]:
        """Return the open recording's progress, or `None`."""
        r = self._recorder
        if r is None or not r.running:
            return None
        return {
            "path": str(r.path),
            "label": r.label,
            "folder": self._recording_folder,
            "elapsed": round(r.elapsed, 1),
            "frames": r.frames,
            "size": r.size,
        }

    def _destination(self, folder) -> Path:
        """Resolve a folder the page asked for, inside `recordings_root`.

        Args:
            folder: The folder, relative to the root; empty for the root.

        Returns:
            The folder's path.

        Raises:
            PermissionError: If it's absolute, climbs out with `..`,
                starts with `~`, or resolves (through a symlink, say)
                outside the root.
        """
        if not isinstance(folder, str) or "\x00" in folder:
            raise PermissionError("not a folder name")
        rel = PurePosixPath(folder.strip().replace("\\", "/"))
        if rel.is_absolute() or PureWindowsPath(folder).drive or ".." in rel.parts or folder.strip().startswith("~"):
            raise PermissionError("absolute paths, '..' and '~' aren't allowed")
        root = self.recordings_root.resolve()
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            raise PermissionError("it leads outside the recordings root")
        return target

    async def _recording_info(self, request: web.Request) -> web.Response:
        """Describe recording: the root, its folders, progress, the last written."""
        return web.json_response({
            "root": str(self.recordings_root),
            "folders": _folders(self.recordings_root),
            "recording": self._progress(),
            "last": self._last,
        })

    async def _recording_start(self, request: web.Request) -> web.Response:
        """Start a recording: `{"label": ..., "folder": ...}`, both optional."""
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        label = body.get("label")
        label = (str(label).strip()[:200] or None) if label is not None else None
        folder = body.get("folder") or ""
        async with self._recording_lock:
            if self._recorder is not None and self._recorder.running:
                return web.json_response({"error": "already recording"}, status=409)
            if self.binder is not None:
                return web.json_response({"error": "binding in progress; end it before recording"}, status=409)
            if self.editor is not None:
                return web.json_response({"error": "editing in progress; close it before recording"}, status=409)
            try:
                destination = self._destination(folder)
            except PermissionError as e:
                logger.warning(
                    "serve_view(%s): refused recording folder %r: %s", self.installation, folder, e
                )
                return web.json_response(
                    {"error": f"refused: {folder!r} isn't a folder under the recordings root ({e})"},
                    status=403,
                )
            try:
                self._recorder = await self.stream.start_recording(label=label, folder=destination)
            except LiveFeedTimeout as e:
                return web.json_response({"error": str(e)}, status=503)
            except OSError as e:
                logger.exception("serve_view(%s): starting a recording failed", self.installation)
                return web.json_response({"error": f"couldn't start: {e}"}, status=500)
            self._recording_folder = str(PurePosixPath(folder.strip())) if folder.strip() else ""
        self._post_status()
        return web.json_response({"path": str(self._recorder.path)})

    async def _recording_stop(self, request: web.Request) -> web.Response:
        """Stop the recording and write it; answer with where it went."""
        async with self._recording_lock:
            recorder = self._recorder
            if recorder is None or not recorder.running:
                return web.json_response({"error": "not recording"}, status=409)
            problems: list[str] = []
            try:
                # Warnings from a handler would print under whichever cell ran last.
                rec = await recorder._stop(stacklevel=2, report=problems.append)
            except Exception as e:
                logger.exception("serve_view(%s): writing %s failed", self.installation, recorder.path)
                return web.json_response({"error": f"writing it failed: {e}"}, status=500)
            finally:
                self._recorder = None
            self._last = {
                "path": str(rec.path),
                "id": rec.id,
                "label": rec.label,
                "seconds": rec.meta["seconds"],
                "frames": {c: m["frames"] for c, m in rec.meta["controllers"].items()},
                "size": sum(f.stat().st_size for f in rec.path.iterdir() if f.is_file()),
                "warnings": problems,
            }
            for message in problems:
                logger.warning("serve_view(%s): %s", self.installation, message)
        self._post_status()
        return web.json_response(self._last)

    def _post_status(self) -> None:
        """Send the status to every tab now, rather than at the next tick."""
        if self._tabs:
            text = json.dumps(self._status())
            for tab in self._tabs:
                tab.post(("status",), text)

    async def _release(self) -> None:
        """Detach from the feeds and give them back to the installation.

        Stopping the stream writes a recording the page left open.
        """
        for feed in self.stream.feeds.values():
            feed._sinks.discard(self)
        await self.stream.stop()
        self._recorder = None

    @web.middleware
    async def _check_request(self, request: web.Request, handler):
        """Refuse a request from another site, or to a name that isn't this machine."""
        origin = request.headers.get("Origin")
        host = request.host
        if not _host_allowed(host, self.host) or (origin is not None and origin != f"http://{host}"):
            logger.warning(
                "serve_view(%s): refused %s %s (Origin %r, Host %r)",
                self.installation, request.method, request.path, origin, host,
            )
            return web.Response(status=403, text="refused: not from this server's page")
        return await handler(request)

    async def _root(self, request: web.Request) -> web.StreamResponse:
        """Redirect `/` to the page."""
        raise web.HTTPFound(self._path)

    async def _page(self, request: web.Request) -> web.Response:
        """Serve the page: one static file, its script inline."""
        csp = (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            f"connect-src 'self' ws://{request.host}; img-src 'self' data:; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'"
        )
        return web.Response(
            text=_page_html(), content_type="text/html",
            headers={"Content-Security-Policy": csp, "Cache-Control": "no-store"},
        )

    async def _reclaim(self, request: web.Request) -> web.Response:
        """Ask every stalled or ended feed for the live feed again."""
        await self.stream.reclaim()
        return web.json_response({"ok": True})

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        """Serve one tab: the view, the latest frames, then everything new."""
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        if not self._running:
            await ws.close(code=WSCloseCode.GOING_AWAY)
            return ws
        tab = _Tab(ws)
        tab.post(("binding",), json.dumps(self._binding_message()))
        tab.post(("edit",), json.dumps(self._edit_message_json()))
        tab.post(("view",), self._view_text)
        for ctrl, feed in self.stream.feeds.items():
            if feed.frame is not None:
                tab.post(("frame", ctrl), _frame_message(self._index[ctrl], feed.frame))
        tab.post(("status",), json.dumps(self._status()))
        self._tabs.add(tab)
        tab.start(self)
        logger.debug("serve_view(%s): tab connected (%d open)", self.installation, len(self._tabs))
        try:
            async for _msg in ws:
                pass  # the page sends nothing over the socket
        finally:
            self._tabs.discard(tab)
            tab.stop()
            logger.debug("serve_view(%s): tab disconnected (%d open)", self.installation, len(self._tabs))
        return ws

    # -- what the page shows: a view, or a binding --

    async def _show(self, name: str, view: "View", runs: dict, ctrls: list[str], bounds=None) -> None:
        """Switch the page to another view, keeping shared feeds open.

        The new stream acquires its feeds before the old one releases
        its own, so a controller both show never reconnects.

        Args:
            name: The view's name.
            view: The view.
            runs: Every run the view binds, by id.
            ctrls: The controllers to stream.
            bounds: The bounds to fit, as the view message sends them.
                Defaults to the view's own.
        """
        old = self.stream
        new = ViewStream(self._installation, name, view, runs, ctrls).start()
        for feed in new.feeds.values():
            feed._sinks.add(self)
        kept = {id(f) for f in new.feeds.values()}
        for feed in old.feeds.values():
            if id(feed) not in kept:
                feed._sinks.discard(self)
        self.stream, self.name, self._bounds = new, name, bounds
        self._index = {c: i for i, c in enumerate(ctrls)}
        self._strides = {c: f.frame.stride if f.frame is not None else None for c, f in new.feeds.items()}
        for tab in self._tabs:
            for key in [k for k in tab.pending if k[0] == "frame"]:
                del tab.pending[key]  # numbered by the old view's controllers
        await old.stop()
        self._post_view(force=True)
        for ctrl, feed in new.feeds.items():
            if feed.frame is not None:
                message = _frame_message(self._index[ctrl], feed.frame)
                for tab in self._tabs:
                    tab.post(("frame", ctrl), message)

    async def _bind(self, binder: "ViewBinder") -> None:
        """Show a binder's binding on the page, and follow its changes.

        Args:
            binder: The binder, already the installation's `_binder`.
        """
        async with self._view_lock:
            if self._resume_edit is not None and self._resume_edit[0] is not binder:
                # A binding from elsewhere replaces the one binding an edit's lines.
                _, edit, before = self._resume_edit
                self._resume_edit = None
                self._watching = before
                logger.warning(
                    "serve_view(%s): the draft of view %r was dropped: a new binding replaced its binding",
                    self.installation, self._edit_name,
                )
            if self.editor is not None:
                logger.warning(
                    "serve_view(%s): the draft of view %r was dropped: a binding started",
                    self.installation, self._edit_name,
                )
                self.editor = None
                self._watching, self._before_edit = self._before_edit, None
                self._post_edit()
            old = self.binder
            if old is not None:
                old.remove_listener(self._on_binder)
            elif self._watching is None:
                stream = self.stream
                self._watching = (self.name, stream.view, stream.runs, list(stream.ctrls), self._bounds)
            # The runs of strokes it keeps (binding an edit's lines) aren't its own.
            shown = self.stream.runs
            self._kept_runs = {s.run: shown[s.run] for s in binder.binding.kept if s.run in shown}
            self.binder = binder
            self._sessions += 1
            self._binding_session = self._sessions
            binder.url = self.url
            binder.add_listener(self._on_binder)
            runs = self._binding_runs(binder)
            wanted = {r.ctrl for r in runs.values()}
            ctrls = [c for c in self._installation._ctrl if c in wanted]
            await self._show(binder.name, binder.binding.view(), runs, ctrls, bounds=_drawing_bounds(binder))
            self._post_binding()
        logger.info("serve_view(%s): binding %r in the page (%d runs)", self.installation, binder.name,
                    len(binder.binding.runs))

    def _on_binder(self, binder: "ViewBinder") -> None:
        """Follow a change to the binder: resend the binding and the view."""
        if binder is not self.binder:
            return
        if binder.closed:
            self._spawn(self._end_binding(binder))
            return
        self.stream.view = binder.binding.view()
        self.stream.runs = self._binding_runs(binder)
        self._post_binding()
        self._post_view()

    async def _end_binding(self, binder: "ViewBinder") -> None:
        """Go back to watching, or editing, once a binder closes.

        A binder binding an edit's lines goes back to editing: from the
        saved view and the lines still unbound if it saved, else the
        draft as it was. Otherwise the saved view, if the binder saved
        one, or what the page watched before binding began.

        Args:
            binder: The binder that closed.
        """
        async with self._view_lock:
            if binder is not self.binder or not self._running:
                return
            binder.remove_listener(self._on_binder)
            self.binder = None
            if self._installation._binder is binder:
                self._installation._binder = None
            self._post_binding()
            resume, self._resume_edit = self._resume_edit, None
            if resume is not None and resume[0] is binder:
                self._watching = None
                await self._resume_editing(binder, resume[1], resume[2])
                return
            target = self._watching
            if binder.saved_step is not None and binder.name in self._installation.cfg.views:
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        view, ctrls, runs = self._installation._view_runs_now(binder.name)
                    for w in caught:
                        logger.warning("serve_view(%s): %s", self.installation, w.message)
                    target = (binder.name, view, runs, ctrls, None)
                except (KeyError, ValueError):
                    logger.exception("serve_view(%s): showing the saved view %r failed", self.installation, binder.name)
            self._watching = None
            await self._show(*target)
        logger.info("serve_view(%s): binding %r ended; showing %r", self.installation, binder.name, self.name)

    def _binding_runs(self, binder: "ViewBinder") -> dict:
        """Return the runs a binding's view shows: its own, then those of strokes it keeps."""
        return {**self._kept_runs, **{r.id: r for r in binder.binding.runs}}

    def _spawn(self, coro) -> None:
        """Run a coroutine in the background, logging it if it fails."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logger.error("serve_view(%s): a background task failed", self.installation, exc_info=t.exception())

        task.add_done_callback(done)

    def _binding_message(self) -> dict:
        """Return the binding message: drawing, bindings, current run."""
        binder = self.binder
        if binder is None:
            return {"type": "binding", "active": False}
        binding = binder.binding
        current = binding.current
        done = len(binding.bound) + len(binding.skipped)
        return {
            "type": "binding",
            "active": True,
            "name": binder.name,
            "session": self._binding_session,
            "step": binder.step,
            "lines": [[_point(a), _point(b)] for a, b in binding.drawing.lines],
            "bound": [
                {"line": line, "run": run_id, "start_end": start_end}
                for run_id, (line, start_end) in binding.bound.items()
            ],
            "skipped": [r.id for r in binding.runs if r.id in binding.skipped],
            "current": None if current is None else {
                "run": current.id,
                "ctrl": self._index.get(current.ctrl),
                "start": current.start,
                "stop": current.stop,
                "len": current.len,
                "number": done + 1,
                "stem": current.stem,
            },
            "cut": binder.cut,
            "runs": len(binding.runs),
            "done": done,
            "lit": binder.lit,
            "paused": binder.paused,
            "saved": binder.saved_step is not None and binder.saved_step == binder.step,
            "message": binder.message,
            "problems": binding.problems(),
        }

    def _post_binding(self) -> None:
        """Send the binding message to every tab."""
        text = json.dumps(self._binding_message())
        for tab in self._tabs:
            tab.post(("binding",), text)

    # -- binding from the page --

    async def _bind_start(self, request: web.Request) -> web.Response:
        """Start binding: `{"name", "svg" or "lines", "ctrl", "overwrite"}`."""
        inst = self._installation
        try:
            body = await _json_body(request)
            name = body.get("name")
            if not isinstance(name, str) or not name.strip():
                raise _BadRequest("a view name is needed")
            name = name.strip()[:100]
            ctrl = body.get("ctrl") or None
            if ctrl is not None and not isinstance(ctrl, str):
                raise _BadRequest("ctrl must be a controller's name")
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                drawing = _drawing_from(body)
        except _BadRequest as e:
            return self._refuse(request, 400, str(e))
        except ValueError as e:
            return self._refuse(request, 400, f"not a drawing: {e}")
        if ctrl is not None and ctrl not in inst._ctrl:
            return self._refuse(request, 404, f"{ctrl!r} isn't a connected controller (have: {list(inst._ctrl)})")
        if name in inst.cfg.views and body.get("overwrite") is not True:
            return self._refuse(request, 409, f"view {name!r} already exists; send overwrite to replace it")
        if self._recorder is not None and self._recorder.running:
            return self._refuse(request, 409, "recording in progress; stop it before binding")
        if self.editor is not None:
            return self._refuse(request, 409, f"editing view {self._edit_name!r}; close it before binding a drawing")
        targets = [ctrl] if ctrl is not None else list(inst._ctrl)
        for c in targets:
            if inst._ctrl[c].buses is None:
                await inst._ctrl[c].fetch_buses()
        with warnings.catch_warnings(record=True) as more:
            warnings.simplefilter("always")
            runs = inst._runs_now(targets)
        reported = [str(w.message) for w in [*caught, *more]]
        for message in reported:
            logger.warning("serve_view(%s): binding %r: %s", self.installation, name, message)
        binder = await inst._new_binder(
            name, drawing, ctrl_name=ctrl, overwrite=True, runs=runs, reason="replaced by a newer binding"
        )
        await self._bind(binder)
        return web.json_response({"binding": self._binding_message(), "warnings": reported})

    async def _bind_click(self, request: web.Request) -> web.Response:
        """Bind the current run to the line nearest `{"x", "y", "step"}`."""
        def act(binder, body, step):
            run, line, start_end = binder.click(_number(body, "x"), _number(body, "y"), step=step)
            return {"bound": {"run": run, "line": line, "start_end": start_end}}
        return await self._bind_act(request, act)

    async def _bind_line(self, request: web.Request) -> web.Response:
        """Bind the current run to `{"line", "start_end", "step"}`."""
        def act(binder, body, step):
            line, start_end = _integer(body, "line"), _integer(body, "start_end")
            run = binder.binding.current
            binder.bind(line, start_end, step=step)
            return {"bound": {"run": run.id, "line": line, "start_end": start_end}}
        return await self._bind_act(request, act)

    async def _bind_skip(self, request: web.Request) -> web.Response:
        """Skip the current run, made on `"step"`."""
        def act(binder, body, step):
            binder.skip(step=step)
            return {}
        return await self._bind_act(request, act)

    async def _bind_undo(self, request: web.Request) -> web.Response:
        """Undo the last bind or skip, made on `"step"`."""
        def act(binder, body, step):
            return {"undone": binder.undo(step=step)}
        return await self._bind_act(request, act)

    async def _bind_lights(self, request: web.Request) -> web.Response:
        """Stop the chase (`{"on": false}`) or light the current run again."""
        def act(binder, body, step):
            on = body.get("on")
            if not isinstance(on, bool):
                raise _BadRequest("on must be true or false")
            if on:
                binder.resume()
            else:
                binder.stop()
            return {}
        return await self._bind_act(request, act, needs_step=False)

    async def _bind_cursor(self, request: web.Request) -> web.Response:
        """Light a cut at `{"index"}`, or the chase again for `null`."""
        def act(binder, body, step):
            index = body.get("index")
            binder.show_cut(None if index is None else _integer(body, "index"))
            return {}
        return await self._bind_act(request, act, needs_step=False)

    async def _bind_split(self, request: web.Request) -> web.Response:
        """Split the current run: `{"index", "first", "second", "step"}`."""
        def act(binder, body, step):
            first, second = body.get("first"), body.get("second")
            if not isinstance(first, str) or not isinstance(second, str):
                raise _BadRequest("first and second must be the pieces' names")
            binder.split(_integer(body, "index"), first.strip(), second.strip(), step=step)
            return {}
        return await self._bind_act(request, act)

    async def _bind_save(self, request: web.Request) -> web.Response:
        """Save the view: into the config, and its file if it has one."""
        binder = self.binder
        if binder is None:
            return self._refuse(request, 409, "not binding")
        try:
            message = binder.save()
        except OSError as e:
            logger.exception("serve_view(%s): saving view %r failed", self.installation, binder.name)
            return web.json_response({"error": f"saving failed: {e}", "binding": self._binding_message()}, status=500)
        return web.json_response({"message": message, "binding": self._binding_message()})

    async def _bind_end(self, request: web.Request) -> web.Response:
        """End binding and go back to watching the saved or earlier view."""
        binder = self.binder
        if binder is None:
            return self._refuse(request, 409, "not binding")
        await binder.close("binding ended from the page")
        await self._end_binding(binder)
        return web.json_response({"view": self.name})

    async def _bind_act(self, request: web.Request, act, *, needs_step: bool = True) -> web.Response:
        """Apply a binding action from the page, answering with the binding.

        Args:
            request: The request; its JSON body goes to `act`.
            act: `act(binder, body, step)`, returning extra fields for
                the answer.
            needs_step: Whether the body must carry the `step` it was
                made on.

        Returns:
            200 with the binding; 409 if it isn't binding or the step is
            out of date; 422 if the binder refused; 400 for a bad body.
        """
        binder = self.binder
        if binder is None:
            return self._refuse(request, 409, "not binding")
        try:
            body = await _json_body(request)
            step = body.get("step")
            if needs_step and (not isinstance(step, int) or isinstance(step, bool)):
                raise _BadRequest("step must be the binding step the action was made on")
            extra = act(binder, body, step if needs_step else None)
        except _BadRequest as e:
            return self._refuse(request, 400, str(e))
        except BindingChanged as e:
            logger.info("serve_view(%s): %s %s refused: %s", self.installation, request.method, request.path, e)
            return web.json_response({"error": str(e), "stale": True, "binding": self._binding_message()}, status=409)
        except ValueError as e:
            logger.info("serve_view(%s): %s refused: %s", self.installation, request.path, e)
            return web.json_response({"error": str(e), "binding": self._binding_message()}, status=422)
        return web.json_response({**extra, "binding": self._binding_message()})

    def _refuse(self, request: web.Request, status: int, error: str) -> web.Response:
        """Log a refused request at WARNING and answer it with the error."""
        logger.warning("serve_view(%s): refused %s %s: %s", self.installation, request.method, request.path, error)
        return web.json_response({"error": error}, status=status)

    # -- editing a view's strokes --

    def _edit_message_json(self) -> dict:
        """Return the edit message: the draft, the free runs, whether it's saved."""
        edit = self.editor
        if edit is None:
            return {"type": "edit", "active": False}
        saved = self._installation.cfg.views.get(self._edit_name)
        return {
            "type": "edit",
            "active": True,
            "name": self._edit_name,
            "session": self._edit_session,
            "step": edit.step,
            # Unrounded, so an end the page snaps to another lands exactly on it.
            "lines": [
                {"run": line.run, "start": [float(v) for v in line.start], "end": [float(v) for v in line.end]}
                for line in edit.lines
            ],
            "free": [r.id for r in edit.free_runs],
            "saved": saved is not None and saved.to_json() == edit.view().to_json(),
            "undo": edit.can_undo,
            "redo": edit.can_redo,
            "message": self._edit_message,
            "problems": edit.problems(),
        }

    def _post_edit(self) -> None:
        """Send the edit message to every tab."""
        text = json.dumps(self._edit_message_json())
        for tab in self._tabs:
            tab.post(("edit",), text)

    def _edit_changed(self) -> None:
        """Show the draft as it is now: the edit message, then the view's."""
        edit = self.editor
        self.stream.view = edit.view()
        self._bounds = _edit_bounds(edit, self.stream.runs)
        self._post_edit()
        self._post_view()

    async def _edit(self, name: str, *, new: bool = False, overwrite: bool = False) -> None:
        """Start editing a view in the page, in every tab.

        Editing the view already being edited does nothing.

        Args:
            name: The view's name in `cfg.views`.
            new: Start from an empty view of that name.
            overwrite: With `new`, allow a name that's already a view;
                saving replaces it.

        Raises:
            KeyError: If there's no such view and `new` is false.
            ValueError: If `new`, the view exists and `overwrite` is false.
            RuntimeError: If binding, recording or another edit is in
                progress.
        """
        inst = self._installation
        if self.binder is not None:
            raise RuntimeError("binding in progress; end it before editing")
        if self._recorder is not None and self._recorder.running:
            raise RuntimeError("recording in progress; stop it before editing")
        if self.editor is not None:
            if self._edit_name == name and not new:
                return
            raise RuntimeError(f"already editing view {self._edit_name!r}; save or close it first")
        if new:
            if name in inst.cfg.views and not overwrite:
                raise ValueError(f"view {name!r} already exists; send overwrite to replace it")
            view = View([])
        elif name not in inst.cfg.views:
            raise KeyError(f"no view {name!r} in the config (have: {sorted(inst.cfg.views)})")
        else:
            view = inst.cfg.views[name]
        runs = await self._all_runs()
        async with self._view_lock:
            if self.editor is not None or self.binder is not None:
                raise RuntimeError("the page started editing or binding meanwhile; try again")
            edit = ViewEdit(view, runs)
            stream = self.stream
            before = (self.name, stream.view, stream.runs, list(stream.ctrls), self._bounds)
            self._edit_message = ""
            await self._start_editing(name, edit, before)
        logger.info("serve_view(%s): editing view %r in the page (%d lines)", self.installation, name, len(edit.lines))

    async def _all_runs(self) -> list["Run"]:
        """Return every connected controller's runs, logging their warnings."""
        inst = self._installation
        for c in inst._ctrl:
            if inst._ctrl[c].buses is None:
                await inst._ctrl[c].fetch_buses()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            runs = inst._runs_now(list(inst._ctrl))
        for w in caught:
            logger.warning("serve_view(%s): %s", self.installation, w.message)
        return runs

    async def _start_editing(self, name: str, edit: ViewEdit, before: tuple) -> None:
        """Show a draft in every tab; call with `_view_lock` held.

        Args:
            name: The view's name.
            edit: The draft.
            before: What to watch when editing ends, as `_show()` takes it.
        """
        self.editor, self._edit_name, self._before_edit = edit, name, before
        self._sessions += 1
        self._edit_session = self._sessions
        if edit.dropped:
            self._edit_message = " ".join(filter(None, [self._edit_message, (
                f"{edit.dropped} aren't runs any more (re-marked boundaries?); "
                "their lines are kept with no run"
            )]))
        runs = {r.id: r for r in edit.runs}
        ctrls = [c for c in self._installation._ctrl if any(r.ctrl == c for r in edit.runs)]
        self._post_edit()
        await self._show(name, edit.view(), runs, ctrls, bounds=_edit_bounds(edit, runs))

    async def _resume_editing(self, binder: "ViewBinder", edit: ViewEdit, before: tuple) -> None:
        """Go back to editing after binding an edit's lines; `_view_lock` held.

        The draft becomes the binder's view (the strokes it kept, then
        the runs it bound) and the lines it left unbound, with the runs
        as they are now: a split it didn't save is dropped, and a stroke
        on one of its pieces becomes a line with no run.

        Args:
            binder: The binder that closed.
            edit: The draft its lines came from.
            before: What to watch when editing ends.
        """
        binding = binder.binding
        left = [binding.drawing.lines[i] for i in binding.free_lines]
        unsaved_splits = len(binder.splits)
        runs = await self._all_runs()
        edit = ViewEdit(binding.view(), runs, lines=left)
        saved = binder.saved_step is not None and binder.saved_step == binder.step
        parts = [f"bound {len(binding.bound)} run(s)" + (" and saved the view" if saved else ", not saved yet")]
        if unsaved_splits:
            parts.append(f"{unsaved_splits} split(s) weren't saved, so they're dropped")
        self._edit_message = "; ".join(parts) + "."
        await self._start_editing(binder.name, edit, before)
        logger.info("serve_view(%s): back to editing view %r after binding", self.installation, binder.name)

    async def _end_edit(self) -> None:
        """Stop editing: watch the view if it's in the config, else what was watched before."""
        inst = self._installation
        async with self._view_lock:
            if self.editor is None:
                return
            name, self.editor = self._edit_name, None
            self._post_edit()
            target, self._before_edit = self._before_edit, None
            if name in inst.cfg.views:
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        view, ctrls, runs = inst._view_runs_now(name)
                    for w in caught:
                        logger.warning("serve_view(%s): %s", self.installation, w.message)
                    target = (name, view, runs, ctrls, None)
                except (KeyError, ValueError):
                    logger.exception("serve_view(%s): showing view %r failed", self.installation, name)
            await self._show(*target)
        logger.info("serve_view(%s): editing %r ended; showing %r", self.installation, name, self.name)

    def _save_edit(self) -> str:
        """Write the draft's view into the config, and its file if it has one.

        Returns:
            What was saved and where.

        Raises:
            OSError: If the file can't be written; the config is left
                as it was.
            ConfigChangedOnDisk: If the file changed on disk since it
                was loaded; the config is left as it was.
        """
        inst, edit, name = self._installation, self.editor, self._edit_name
        cfg = inst.cfg
        view = edit.view()
        had, previous = name in cfg.views, cfg.views.get(name)
        cfg.views[name] = view
        where = "the config"
        if cfg.path is not None:
            try:
                inst.save_cfg()
            except BaseException:
                if had:
                    cfg.views[name] = previous
                else:
                    del cfg.views[name]
                raise
            where = str(cfg.path)
        message = f"saved view {name!r} ({len(view.strokes)} strokes) to {where}"
        if edit.unbound:
            message += f"; the {len(edit.unbound)} line(s) with no run aren't in it"
        logger.info("serve_view(%s): %s", self.installation, message)
        self._edit_message = message
        self._post_edit()
        return message

    async def _edit_start(self, request: web.Request) -> web.Response:
        """Start editing: `{"name", "new", "overwrite"}`."""
        try:
            body = await _json_body(request)
            name = body.get("name")
            if not isinstance(name, str) or not name.strip():
                raise _BadRequest("a view name is needed")
            await self._edit(name.strip()[:100], new=body.get("new") is True, overwrite=body.get("overwrite") is True)
        except _BadRequest as e:
            return self._refuse(request, 400, str(e))
        except KeyError as e:
            return self._refuse(request, 404, e.args[0])
        except (RuntimeError, ValueError) as e:
            return self._refuse(request, 409, str(e))
        return web.json_response({"edit": self._edit_message_json()})

    async def _edit_add(self, request: web.Request) -> web.Response:
        """Add a line: `{"start", "end", "run" (or null), "step"}`."""
        def act(edit, body, step):
            run = body.get("run")
            if run is not None and not isinstance(run, str):
                raise _BadRequest("run must be a run's id, or null")
            return {"index": edit.add(_pair(body, "start"), _pair(body, "end"), run, step=step)}
        return await self._edit_act(request, act)

    async def _edit_move(self, request: web.Request) -> web.Response:
        """Move a line's ends: `{"index", "start" and/or "end", "step"}`."""
        def act(edit, body, step):
            if body.get("start") is None and body.get("end") is None:
                raise _BadRequest("send start, end or both")
            start = None if body.get("start") is None else _pair(body, "start")
            end = None if body.get("end") is None else _pair(body, "end")
            edit.move(_integer(body, "index"), start, end, step=step)
            return {}
        return await self._edit_act(request, act)

    async def _edit_run(self, request: web.Request) -> web.Response:
        """Bind a line to a run, or unbind it: `{"index", "run" (or null), "step"}`."""
        def act(edit, body, step):
            if "run" not in body or (body["run"] is not None and not isinstance(body["run"], str)):
                raise _BadRequest("run must be a run's id, or null to unbind the line")
            edit.assign(_integer(body, "index"), body["run"], step=step)
            return {}
        return await self._edit_act(request, act)

    async def _edit_reverse(self, request: web.Request) -> web.Response:
        """Swap a line's ends: `{"index", "step"}`."""
        def act(edit, body, step):
            edit.reverse(_integer(body, "index"), step=step)
            return {}
        return await self._edit_act(request, act)

    async def _edit_remove(self, request: web.Request) -> web.Response:
        """Remove a line: `{"index", "step"}`."""
        def act(edit, body, step):
            edit.remove(_integer(body, "index"), step=step)
            return {}
        return await self._edit_act(request, act)

    async def _edit_undo(self, request: web.Request) -> web.Response:
        """Undo the last change, made on `"step"`."""
        return await self._edit_act(request, lambda edit, body, step: {"undone": edit.undo(step=step)})

    async def _edit_redo(self, request: web.Request) -> web.Response:
        """Redo the last change undone, made on `"step"`."""
        return await self._edit_act(request, lambda edit, body, step: {"redone": edit.redo(step=step)})

    async def _edit_save(self, request: web.Request) -> web.Response:
        """Save the draft's view: into the config, and its file if it has one."""
        if self.editor is None:
            return self._refuse(request, 409, "not editing")
        try:
            message = self._save_edit()
        except (OSError, ConfigChangedOnDisk) as e:
            logger.exception("serve_view(%s): saving view %r failed", self.installation, self._edit_name)
            return web.json_response({"error": f"saving failed: {e}", "edit": self._edit_message_json()}, status=500)
        return web.json_response({"message": message, "edit": self._edit_message_json()})

    async def _edit_bind(self, request: web.Request) -> web.Response:
        """Bind the lines with no run to the runs not in the view, with the lights on."""
        edit = self.editor
        if edit is None:
            return self._refuse(request, 409, "not editing")
        if not edit.unbound:
            return self._refuse(request, 422, "no lines without a run to bind; draw them first")
        free = edit.free_runs
        if not free:
            return self._refuse(request, 422, "every run is in the view already; no run is left to bind")
        name, before = self._edit_name, self._before_edit
        binder = await self._installation._new_binder(
            name, edit.drawing(), overwrite=True, runs=free, kept=edit.view().strokes,
            reason="replaced by a binding of a view's new lines",
        )
        self._resume_edit = (binder, edit, before)
        self.editor, self._before_edit = None, None
        self._post_edit()
        await self._bind(binder)
        return web.json_response({"binding": self._binding_message()})

    async def _edit_end(self, request: web.Request) -> web.Response:
        """Stop editing and go back to watching (what isn't saved is dropped)."""
        if self.editor is None:
            return self._refuse(request, 409, "not editing")
        await self._end_edit()
        return web.json_response({"view": self.name})

    async def _edit_act(self, request: web.Request, act) -> web.Response:
        """Apply an edit from the page, answering with the edit message.

        Args:
            request: The request; its JSON body goes to `act`.
            act: `act(edit, body, step)`, returning extra fields for the
                answer.

        Returns:
            200 with the edit; 409 if it isn't editing or the step is out
            of date; 422 if the edit refused; 400 for a bad body.
        """
        edit = self.editor
        if edit is None:
            return self._refuse(request, 409, "not editing")
        try:
            body = await _json_body(request)
            step = body.get("step")
            if not isinstance(step, int) or isinstance(step, bool):
                raise _BadRequest("step must be the edit step the action was made on")
            extra = act(edit, body, step)
        except _BadRequest as e:
            return self._refuse(request, 400, str(e))
        except EditChanged as e:
            logger.info("serve_view(%s): %s refused: %s", self.installation, request.path, e)
            return web.json_response({"error": str(e), "stale": True, "edit": self._edit_message_json()}, status=409)
        except ValueError as e:
            logger.info("serve_view(%s): %s refused: %s", self.installation, request.path, e)
            return web.json_response({"error": str(e), "edit": self._edit_message_json()}, status=422)
        logger.debug("serve_view(%s): %s (step %d)", self.installation, request.path, edit.step)
        self._edit_message = ""
        self._edit_changed()
        return web.json_response({**extra, "edit": self._edit_message_json()})


class _BadRequest(Exception):
    """A request body the page shouldn't have sent."""


async def _json_body(request: web.Request) -> dict:
    """Return a request's JSON object body.

    Raises:
        _BadRequest: If it isn't a JSON object.
    """
    try:
        body = await request.json()
    except ValueError:
        raise _BadRequest("the body must be JSON") from None
    if not isinstance(body, dict):
        raise _BadRequest("the body must be a JSON object")
    return body


def _number(body: dict, key: str) -> float:
    """Return a finite number from a request body.

    Raises:
        _BadRequest: If it's missing or not a finite number.
    """
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise _BadRequest(f"{key} must be a number")
    return float(value)


def _integer(body: dict, key: str) -> int:
    """Return an integer from a request body.

    Raises:
        _BadRequest: If it's missing or not an integer.
    """
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _BadRequest(f"{key} must be an integer")
    return value


def _drawing_from(body: dict) -> Drawing:
    """Return the drawing a start request sends: `"svg"` text or `"lines"`.

    SVG is only ever parsed as text: `Drawing.from_svg()` would read a
    string that isn't markup as a file's path.

    Raises:
        _BadRequest: If neither is sent, or either is malformed.
        ValueError: If the SVG can't be parsed or has no lines.
    """
    svg, lines = body.get("svg"), body.get("lines")
    if svg is not None:
        if not isinstance(svg, str) or not svg.lstrip().startswith("<"):
            raise _BadRequest("svg must be the SVG text itself, starting with '<'")
        return Drawing.from_svg(svg)
    if lines is not None:
        bad = _BadRequest(f"lines must be a list of up to {MAX_LINES} [[x0, y0], [x1, y1]] pairs of numbers")
        if not isinstance(lines, list) or not 0 < len(lines) <= MAX_LINES:
            raise bad
        out = []
        for line in lines:
            if not isinstance(line, list) or len(line) != 2:
                raise bad
            points = []
            for p in line:
                if not isinstance(p, list) or len(p) != 2:
                    raise bad
                try:
                    points.append((_number({"v": p[0]}, "v"), _number({"v": p[1]}, "v")))
                except _BadRequest:
                    raise bad from None
            out.append(tuple(points))
        return Drawing(out)
    raise _BadRequest("send the drawing as svg (the SVG text) or lines")


def _pair(body: dict, key: str) -> tuple[float, float]:
    """Return a point, `[x, y]`, from a request body.

    Raises:
        _BadRequest: If it isn't two finite numbers.
    """
    p = body.get(key)
    if not isinstance(p, list) or len(p) != 2:
        raise _BadRequest(f"{key} must be [x, y]")
    try:
        return (_number({"v": p[0]}, "v"), _number({"v": p[1]}, "v"))
    except _BadRequest:
        raise _BadRequest(f"{key} must be [x, y], two numbers") from None


def _drawing_bounds(binder: "ViewBinder") -> list:
    """Return the bounds a binding's page fits: the drawing and kept strokes, with room."""
    binding = binder.binding
    points = [p for line in binding.drawing.lines for p in line]
    points += [p for s in binding.kept for p in (s.start, s.end)]
    lo, hi = _plot_bounds(np.array(points, dtype=float))
    return [_point(lo), _point(hi)]


def _edit_bounds(edit: ViewEdit, runs: dict) -> list:
    """Return the bounds an edit's page fits: every line and LED, with room.

    An empty draft gets `EMPTY_BOUNDS`, so there's room to draw.
    """
    ends = np.array([p for line in edit.lines for p in (line.start, line.end)], dtype=float).reshape(-1, 2)
    points = np.concatenate([ends, _view_positions(edit.view(), runs)])
    lo, hi = _plot_bounds(points if len(points) else np.array(EMPTY_BOUNDS))
    return [_point(lo), _point(hi)]


class _Tab:
    """One open tab: what's waiting to be sent to it, and the task sending it.

    Messages are kept by key, so a slow tab gets each controller's
    latest frame rather than a growing backlog.
    """

    def __init__(self, ws: web.WebSocketResponse):
        """Wrap a tab's WebSocket.

        Args:
            ws: The prepared WebSocket.
        """
        self.ws = ws
        self.pending: dict[tuple, object] = {}
        self.ready = asyncio.Event()
        self.task: Optional[asyncio.Task] = None

    def post(self, key: tuple, message) -> None:
        """Queue a message, replacing one with the same key."""
        self.pending.pop(key, None)
        self.pending[key] = message
        self.ready.set()

    def start(self, server: ViewServer) -> None:
        """Start sending."""
        self.task = asyncio.ensure_future(self._send(server))

    def stop(self) -> None:
        """Stop sending."""
        if self.task is not None:
            self.task.cancel()
            self.task = None

    async def close(self, text: str) -> None:
        """Send a last message and close the socket."""
        self.stop()
        try:
            await self.ws.send_str(text)
            await self.ws.close(code=WSCloseCode.GOING_AWAY)
        except (ConnectionError, RuntimeError):
            pass

    async def _send(self, server: ViewServer) -> None:
        """Send whatever is pending, oldest key first, until the tab goes."""
        try:
            while not self.ws.closed:
                await self.ready.wait()
                self.ready.clear()
                pending, self.pending = self.pending, {}
                for message in pending.values():
                    if isinstance(message, bytes):
                        await self.ws.send_bytes(message)
                    else:
                        await self.ws.send_str(message)
        except asyncio.CancelledError:
            raise
        except (ConnectionError, RuntimeError):
            pass  # the tab went away mid-send; its handler cleans up
        except Exception:
            logger.exception("serve_view(%s): sending to a tab failed", server.installation)
            await self.ws.close()


def _page_html() -> str:
    """Return the page, from the package's `static/view.html`."""
    return (importlib.resources.files("wled_conductor") / "static" / "view.html").read_text(encoding="utf-8")


def _folders(root: Path, depth: int = 2) -> list[str]:
    """Return the folders under a recordings root, not counting recordings.

    Args:
        root: The root.
        depth: How many levels down to look.

    Returns:
        Their paths relative to the root, sorted.
    """
    out: list[str] = []

    def walk(folder: Path, level: int) -> None:
        try:
            children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            return
        for child in children:
            if (child / SIDECAR).exists() or any(child.glob("*" + PART)):
                continue  # a recording, not a folder of them
            out.append(child.relative_to(root).as_posix())
            if level < depth:
                walk(child, level + 1)

    walk(root, 1)
    return out


def _frame_message(index: int, frame: "LiveFrame") -> bytes:
    """Encode a frame: `b"F"`, controller index, stride (2 bytes), RGB."""
    return b"F" + bytes([index]) + frame.stride.to_bytes(2, "big") + frame.pixels.tobytes()


def _point(p) -> list[float]:
    """Return a point as a JSON pair, rounded to what a screen can show."""
    return [round(float(p[0]), 3), round(float(p[1]), 3)]


def _page_url(host: str, port: int, path: str) -> str:
    """Return the page's address on one host."""
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}{path}"


def _host_allowed(host_header: str, bound: str) -> bool:
    """Return whether a `Host` header names this machine.

    An IP address, `localhost`, the address listened on or the
    machine's own name pass. A page on any other name could be a site
    whose name an attacker pointed at this machine (DNS rebinding);
    its requests would carry a matching `Origin`, so `Host` is checked
    too.
    """
    try:
        name = (URL(f"http://{host_header}").host or "").lower().rstrip(".")
    except ValueError:
        return False
    if not name:
        return False
    try:
        ipaddress.ip_address(name.strip("[]"))
        return True
    except ValueError:
        pass
    machine = socket.gethostname().lower()
    names = {"localhost", bound.lower(), machine, machine.removesuffix(".local"), machine.removesuffix(".local") + ".local"}
    return name in names


def _lan_address() -> Optional[str]:
    """Return this machine's address on its LAN, if it has one.

    Connecting a UDP socket sends nothing; it only picks the interface
    a packet would leave by.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None
