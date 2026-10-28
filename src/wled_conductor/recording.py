"""Recording a stream: a view's frames on disk, with what produced them.

`ViewStream.record()` (or `Installation.record_view()`) keeps every
frame each controller in a view sends for a while, then writes one
directory per recording under
`~/.wled_conductor/recordings/<installation>/<id>/`:

- `frames.npz`: per controller, `frames_<ctrl>` (an `(n, pixels, 3)`
  uint8 array of the frames as sent), `t_<ctrl>` (each frame's arrival,
  in seconds from the start) and `xy_<ctrl>` (each frame pixel's
  position on the view, `NaN` where the view doesn't place it). Frame
  pixel `k` is LED `k * stride`; the LEDs between sampled ones aren't
  stored.
- `recording.json`: everything needed to interpret and replay it (see
  `Recording.meta`).

```json
{"schema": 1, "id": "20261027-203558-123", "installation": "tree",
 "label": "rain", "started_at": "2026-10-28T03:35:58.123+00:00",
 "seconds": 10.0, "fps": null, "layout": "string",
 "view": {"name": "columns", "strokes": [...]},
 "runs": {"t0.pin0.trunk": {"ctrl": "t0", "start": 0, "stop": 40}},
 "controllers": {"t0": {"key": "mac:aabbccddeeff", "ver": "16.0.1",
   "led_count": 1040, "pixels": 520, "stride": 2, "frames": 190,
   "layout": "string", "segment_names": {"0": "trunk"},
   "push": {"at": "...", "kind": "sync", "command": {...}},
   "output": {"gamma": {...}, "led": {...}, "buses": [...]}}},
 "states": [{"t": 0.0, "ctrl": "t0", "state": {...}, "look": [...]}],
 "pushes": [{"t": 4.2, "record": {...}}]}
```

The frames are the live feed: what WLED computed, before color gamma
and the current limiter. `output` holds each controller's settings for
both, so a consumer can tell how far the LEDs differed from it.
"""

from __future__ import annotations

import asyncio
import json
import time
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import numpy as np

from ._jsonfile import DATA_DIR, atomic_write_json, check_schema, read_json
from .models import State
from .push_log import PushedController, PushRecord

if TYPE_CHECKING:
    from .device import Device
    from .live_stream import ViewStream
    from .live_view import LiveFrame

DEFAULT_DIR = DATA_DIR / "recordings"
"""Where recordings live by default, one subdirectory per installation."""
SCHEMA_VERSION = 1
"""The sidecar schema this version reads and writes."""
SIDECAR = "recording.json"
"""The sidecar's file name in a recording's directory."""
FRAMES = "frames.npz"
"""The frames' file name in a recording's directory."""


def look_of(device: "Device", state: dict) -> list[dict]:
    """Describe a state's segments as authored: effects and palettes by name.

    Ids differ between firmware versions and controllers; names don't.

    Args:
        device: The controller the state is from, whose catalogs resolve
            its ids.
        state: A state, `State.todict()`-shaped.

    Returns:
        Per segment, `{"id", "fx", "pal", "col"}`: `fx` is
        `{"key", "name", "params"}` (`None` when the id doesn't resolve),
        `pal` is `{"key", "name", "kind"}` (likewise), `col` the colors
        as sent.
    """
    looks = []
    for seg in State.from_json(dict(state)).seg or []:
        try:
            effect = device.fx.from_segment(seg) if device.fx is not None else None
        except (TypeError, ValueError, KeyError):
            effect = None
        try:
            palette = device.palettes[seg.pal] if device.palettes is not None else None
        except (KeyError, ValueError, TypeError):
            palette = None
        looks.append({
            "id": seg.id,
            "fx": None if effect is None else {
                "key": effect.key, "name": effect.wled_name, "params": effect.values,
            },
            "pal": None if palette is None else {
                "key": palette.key, "name": palette.name, "kind": palette.kind,
            },
            "col": seg.col,
        })
    return looks


@dataclass
class Recording:
    """One recording on disk: a view's frames, and what produced them.

    Made by `ViewStream.record()` and `Installation.record_view()`; list
    them with `Installation.recordings()`, or open one with `load()`.
    Frames are read from disk on first use.
    """

    path: Path
    """The recording's directory."""
    meta: dict
    """The sidecar (`recording.json`), as described in the module docs."""
    _arrays: Optional[dict[str, np.ndarray]] = field(default=None, repr=False)

    @classmethod
    def load(cls, path) -> "Recording":
        """Open a recording from its directory.

        Args:
            path: The recording's directory.

        Returns:
            The recording; frames load on first use.

        Raises:
            FileNotFoundError: If the directory has no sidecar.
            SchemaVersionError: If a newer wled_conductor wrote it.
        """
        path = Path(path)
        meta = read_json(path / SIDECAR)
        check_schema(meta, path / SIDECAR, SCHEMA_VERSION)
        return cls(path, meta)

    @property
    def id(self) -> str:
        """The recording's id: its start, in local time, to the millisecond."""
        return self.meta["id"]

    @property
    def label(self) -> Optional[str]:
        """The label it was recorded with, if any."""
        return self.meta.get("label")

    @property
    def ctrls(self) -> list[str]:
        """The controllers recorded."""
        return list(self.meta["controllers"])

    def frames(self, ctrl: str) -> np.ndarray:
        """Return one controller's frames.

        Args:
            ctrl: The controller's name.

        Returns:
            An `(n, pixels, 3)` uint8 array, oldest first.
        """
        return self._load()[f"frames_{ctrl}"]

    def times(self, ctrl: str) -> np.ndarray:
        """Return when each of a controller's frames arrived.

        Args:
            ctrl: The controller's name.

        Returns:
            Seconds from the recording's start, one per frame.
        """
        return self._load()[f"t_{ctrl}"]

    def positions(self, ctrl: str) -> np.ndarray:
        """Return where each of a controller's frame pixels sits on the view.

        Args:
            ctrl: The controller's name.

        Returns:
            A `(pixels, 2)` array of `(x, y)`, `NaN` for a pixel the
            view doesn't place.
        """
        return self._load()[f"xy_{ctrl}"]

    @property
    def push(self) -> PushRecord:
        """The look at the start, as a push `Installation.replay()` takes.

        Each controller's state when recording began, with the command
        that produced it where the push log has it.
        """
        controllers = {}
        for ctrl, c in self.meta["controllers"].items():
            state = next(s["state"] for s in self.meta["states"] if s["ctrl"] == ctrl)
            controllers[ctrl] = PushedController(
                key=c["key"],
                ver=c.get("ver"),
                layout=c.get("layout"),
                command=(c.get("push") or {}).get("command") or {},
                state=state,
            )
        return PushRecord(
            at=self.meta["started_at"],
            kind="recording",
            layout=self.meta.get("layout"),
            summary=self.label or self.id,
            controllers=controllers,
        )

    def _load(self) -> dict[str, np.ndarray]:
        """Read the frames file once."""
        if self._arrays is None:
            with np.load(self.path / FRAMES) as data:
                self._arrays = {k: data[k] for k in data.files}
        return self._arrays

    def __str__(self) -> str:
        frames = ", ".join(f"{c}: {m['frames']}" for c, m in self.meta["controllers"].items())
        label = f"  {self.label}" if self.label else ""
        return f"{self.id}{label}  [{self.meta['view']['name']}]  {self.meta['seconds']:g}s  frames {frames}"


class Recordings(list):
    """Recordings, oldest first, that print one line each."""

    def __str__(self) -> str:
        return "\n".join(str(r) for r in self) if self else "(no recordings)"

    def __repr__(self) -> str:
        return str(self)

    def _repr_pretty_(self, p, cycle) -> None:
        p.text(str(self))


def list_recordings(
    installation: str, directory: Optional[Path] = None, last: Optional[int] = None
) -> Recordings:
    """Return one installation's recordings, oldest first.

    Directories without a readable sidecar are skipped.

    Args:
        installation: The installation's name.
        directory: The recordings root. Defaults to
            `~/.wled_conductor/recordings/`.
        last: How many of the newest to return. Defaults to all.

    Returns:
        The recordings.
    """
    directory = (Path(directory) if directory is not None else DEFAULT_DIR) / installation
    if not directory.is_dir():
        return Recordings()
    paths = sorted(p for p in directory.iterdir() if (p / SIDECAR).is_file())
    if last is not None:
        paths = paths[-last:] if last > 0 else []
    out = Recordings()
    for p in paths:
        try:
            out.append(Recording.load(p))
        except (OSError, ValueError, KeyError):
            continue
    return out


class _Recorder:
    """Collects one recording from a stream's feeds while it runs."""

    def __init__(self, stream: "ViewStream", *, fps: Optional[float]):
        """Set up a recorder; `start()` attaches it to the feeds.

        Args:
            stream: The stream to record.
            fps: The most frames kept per second per controller, or
                `None` for every frame.
        """
        self.stream = stream
        self.period = 1 / fps if fps else 0.0
        self.t0 = 0.0
        self.frames: dict[str, list[np.ndarray]] = {c: [] for c in stream.feeds}
        self.times: dict[str, list[float]] = {c: [] for c in stream.feeds}
        self.dropped: dict[str, int] = {c: 0 for c in stream.feeds}
        # Each controller's frame from just before the start: its size and stride.
        self.first: dict[str, "LiveFrame"] = {}
        self.states: list[dict] = []
        self.pushes: list[dict] = []
        self.start_states: dict[str, dict] = {}
        self._due: dict[str, float] = {c: 0.0 for c in stream.feeds}
        self._last_state: dict[str, dict] = {}

    def start(self) -> None:
        """Start keeping frames, state changes and pushes."""
        self.t0 = time.monotonic()
        for ctrl, feed in self.stream.feeds.items():
            if feed.frame is not None:
                self.first[ctrl] = feed.frame
            if feed.state is not None:
                self.on_state(ctrl, feed.state, t=0.0)
                self.start_states[ctrl] = self._last_state[ctrl]
            feed._sinks.add(self)
        self.stream._installation._recorders.add(self)

    def stop(self) -> None:
        """Stop keeping anything."""
        for feed in self.stream.feeds.values():
            feed._sinks.discard(self)
        self.stream._installation._recorders.discard(self)

    def on_frame(self, ctrl: str, frame: "LiveFrame") -> None:
        """Keep a frame, unless it comes sooner than the frame-rate cap allows."""
        now = time.monotonic()
        if now < self._due[ctrl]:
            return
        # Keep the cap on average despite jitter; after a gap, start the grid afresh.
        due = self._due[ctrl] + self.period
        self._due[ctrl] = due if due > now else now + self.period
        if _shape(frame) != _shape(self.first.setdefault(ctrl, frame)):
            self.dropped[ctrl] += 1
            return
        self.frames[ctrl].append(frame.pixels.copy())
        self.times[ctrl].append(now - self.t0)

    def on_state(self, ctrl: str, state: dict, t: Optional[float] = None) -> None:
        """Keep a pushed state, if it changed."""
        state = State.from_json(dict(state)).todict()
        if self._last_state.get(ctrl) == state:
            return
        self._last_state[ctrl] = state
        device = self.stream._installation._ctrl[ctrl]
        self.states.append({
            "t": time.monotonic() - self.t0 if t is None else t,
            "ctrl": ctrl,
            "state": state,
            "look": look_of(device, state),
        })

    def on_push(self, record: PushRecord) -> None:
        """Keep a push the installation made while recording."""
        self.pushes.append({"t": time.monotonic() - self.t0, "record": record.to_json()})


async def record(
    stream: "ViewStream",
    seconds: float,
    *,
    fps: Optional[float] = None,
    label: Optional[str] = None,
    directory: Optional[Path] = None,
) -> Recording:
    """Record a running stream for a while and write it to disk.

    `ViewStream.record()` is the public entry point; see it for details.

    Args:
        stream: The running stream.
        seconds: How long to record.
        fps: The most frames kept per second per controller.
        label: A free-text label stored with it.
        directory: The recordings root.

    Returns:
        The recording.
    """
    inst = stream._installation
    ctrls = list(stream.feeds)
    await stream.wait_for_frames()
    # Fetched before recording: WLED sends no live frame while a request is in flight.
    outputs = dict(zip(ctrls, await asyncio.gather(*(_output_settings(inst._ctrl[c]) for c in ctrls))))
    started_at = datetime.now(timezone.utc)
    recorder = _Recorder(stream, fps=fps)
    recorder.start()
    try:
        await asyncio.sleep(seconds)
    finally:
        recorder.stop()

    root = Path(directory) if directory is not None else DEFAULT_DIR
    rec_id = f"{started_at.astimezone():%Y%m%d-%H%M%S}-{started_at.microsecond // 1000:03d}"
    path = root / (inst.cfg.name or "unnamed") / rec_id
    path.mkdir(parents=True, exist_ok=False)

    arrays: dict[str, np.ndarray] = {}
    controllers: dict[str, dict] = {}
    start_states = recorder.start_states
    last_pushes = _last_pushes(inst, start_states)
    for ctrl in ctrls:
        device = inst._ctrl[ctrl]
        first = recorder.first.get(ctrl)
        pixels = first.pixels.shape[0] if first is not None else 0
        stride = first.stride if first is not None else None
        arrays[f"frames_{ctrl}"] = (
            np.stack(recorder.frames[ctrl]) if recorder.frames[ctrl]
            else np.zeros((0, pixels, 3), dtype=np.uint8)
        )
        arrays[f"t_{ctrl}"] = np.asarray(recorder.times[ctrl], dtype=float)
        arrays[f"xy_{ctrl}"] = _pixel_positions(stream, ctrl, pixels, stride or 1)
        segments = State.from_json(dict(start_states.get(ctrl) or {})).seg or []
        layout, names = inst._live_layout(ctrl, segments)
        controllers[ctrl] = {
            "key": device.device_identity.key,
            "ver": (device.info or {}).get("ver"),
            "led_count": device._led_count(),
            "pixels": pixels,
            "stride": stride,
            "width": first.width if first is not None else None,
            "height": first.height if first is not None else None,
            "frames": len(recorder.frames[ctrl]),
            "dropped": recorder.dropped[ctrl],
            "layout": layout,
            "segment_names": {str(k): v for k, v in names.items()},
            "push": last_pushes.get(ctrl),
            "output": outputs[ctrl],
        }
    meta = {
        "schema": SCHEMA_VERSION,
        "id": rec_id,
        "installation": inst.cfg.name,
        "label": label,
        "started_at": started_at.isoformat(),
        "seconds": seconds,
        "fps": fps,
        "layout": inst.curr_layout,
        "view": {"name": stream.name, **stream.view.to_json()},
        "runs": {
            rid: {"ctrl": r.ctrl, "start": r.start, "stop": r.stop}
            for rid, r in stream.runs.items()
        },
        "controllers": controllers,
        "states": recorder.states,
        "pushes": recorder.pushes,
    }
    np.savez_compressed(path / FRAMES, **arrays)
    # The sidecar goes last: a directory with one is complete.
    atomic_write_json(path / SIDECAR, meta)
    empty = [c for c in ctrls if not recorder.frames[c]]
    if empty:
        warnings.warn(
            f"record(): no frames from {empty} -- another client (an open Peek?) may "
            "hold the feed.",
            RuntimeWarning,
            stacklevel=3,
        )
    dropped = {c: n for c, n in recorder.dropped.items() if n}
    if dropped:
        warnings.warn(
            f"record(): frames whose size changed mid-recording were left out: {dropped}",
            RuntimeWarning,
            stacklevel=3,
        )
    return Recording(path, json.loads(json.dumps(meta)), dict(arrays))


def _shape(frame: "LiveFrame") -> tuple:
    """Return what must stay the same between a recording's frames."""
    return frame.pixels.shape, frame.width, frame.height


async def _output_settings(device: "Device") -> dict:
    """Fetch a controller's color gamma and current-limiter settings.

    Args:
        device: The controller.

    Returns:
        `{"gamma": light.gc, "led": hw.led without its buses, "buses":
        [...]}`, from `/json/cfg` as the firmware reports them; each bus
        keeps its pin, range and its own limiter fields.
    """
    cfg = await device._fetch_cfg()
    led = dict((cfg.get("hw") or {}).get("led") or {})
    ins = led.pop("ins", None) or []
    bus_keys = ("pin", "start", "len", "type", "ledma", "maxpwr")
    return {
        "gamma": (cfg.get("light") or {}).get("gc"),
        "led": led,
        "buses": [{k: b[k] for k in bus_keys if k in b} for b in ins],
    }


def _pixel_positions(stream: "ViewStream", ctrl: str, pixels: int, stride: int) -> np.ndarray:
    """Return each frame pixel's position on the stream's view.

    Args:
        stream: The stream.
        ctrl: The controller.
        pixels: Frame pixels per frame.
        stride: LEDs per frame pixel.

    Returns:
        A `(pixels, 2)` array, `NaN` where the view places no LED.
    """
    xy = np.full((pixels, 2), np.nan)
    for stroke in stream.view.strokes:
        run = stream.runs.get(stroke.run)
        if run is None or run.ctrl != ctrl:
            continue
        leds = np.arange(run.start, run.stop)
        pos = stroke.positions(run.len)
        sent = (leds % stride == 0) & (leds // stride < pixels)
        xy[leds[sent] // stride] = pos[sent]
    return xy


def _last_pushes(inst, start_states: dict[str, dict]) -> dict[str, dict]:
    """Find each controller's last logged push, if it still shows.

    A push counts when its resulting look matches the controller's state
    at the start (a `LOOK` diff finds nothing that counts); after an edit
    in the WLED app, say, it doesn't.

    Args:
        inst: The installation.
        start_states: `{ctrl: state}` at the start.

    Returns:
        `{ctrl: {"at", "kind", "command"}}` for the controllers that have
        one.
    """
    from .segment_diff import DiffKind, diff_states

    found: dict[str, dict] = {}
    try:
        records = inst._push_log.read(last=50)
    except OSError:
        return found
    for rec in reversed(records):
        for pc in rec.controllers.values():
            ctrl = inst.ctrl_by_identity_key.get(pc.key)
            if ctrl is None or ctrl in found or ctrl not in start_states:
                continue
            found[ctrl] = (
                {"at": rec.at, "kind": rec.kind, "command": pc.command}
                if diff_states(pc.state, start_states[ctrl], DiffKind.LOOK).equal
                else None
            )
    return {c: p for c, p in found.items() if p is not None}
