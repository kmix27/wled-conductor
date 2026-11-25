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
- a JSON `closed` message when the server stops, with the reason (and
  `moved_to`, the newer server's page, when one replaced it).

```json
{"type": "view", "installation": "tree", "view": "columns",
 "bounds": [[-4.8, -4.8], [84.8, 84.8]],
 "controllers": [{"name": "t0", "led_count": 1040, "stride": 2,
   "frame": true, "state": true, "layout": "string",
   "applied": "string"}],
 "runs": {"t0.pin0.trunk": {"ctrl": 0, "start": 0, "stop": 40}},
 "strokes": [{"run": "t0.pin0.trunk", "start": [0, 0], "end": [0, 40]}],
 "segments": [{"ctrl": 0, "id": 0, "name": "trunk", "start": 0,
   "stop": 40, "on": true, "fx": "Rainbow", "pal": "Lava"}],
 "labels": [{"ctrl": 0, "name": "trunk", "at": [0, 20], "angle": 90}],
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
import socket
import webbrowser
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Optional
from urllib.parse import quote

from aiohttp import WSCloseCode, WSMsgType, web
from yarl import URL

from .live_stream import ViewStream
from .live_view import LiveFeedTimeout, ViewCapture, _plot_bounds, _view_positions
from .models import State
from .recording import PART, SIDECAR, Recorder, look_of

if TYPE_CHECKING:
    from .live_view import LiveFrame, View
    from .runs import Run

logger = logging.getLogger(__name__)

FIRST_FRAME_TIMEOUT = 3.0
"""Seconds `serve_view()` waits for every controller's first frame."""
STATUS_PERIOD = 0.5
"""Seconds between status messages."""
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

    def _post_view(self) -> None:
        """Rebuild the view message and post it to every tab, if it changed."""
        text = self._build_view()
        if text == self._view_text:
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
        lo, hi = _plot_bounds(_view_positions(view, runs))
        capture = ViewCapture(self.name, view, runs, {}, all_segments, layouts, names)
        message = {
            "type": "view",
            "installation": self.installation,
            "view": self.name,
            "bounds": [_point(lo), _point(hi)],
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
        app = web.Application(middlewares=[self._check_request])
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
        """Add the recording routes."""
        app.router.add_get(self._path + "/recording", self._recording_info)
        app.router.add_post(self._path + "/recording", self._recording_start)
        app.router.add_post(self._path + "/recording/stop", self._recording_stop)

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
