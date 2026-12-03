"""Recording a stream: a view's frames on disk, with what produced them.

`ViewStream.record()` (or `Installation.record_view()`) keeps every
frame each controller in a view sends for a while, and
`ViewStream.start_recording()` until its `Recorder` is stopped; each
writes one directory per recording, `<folder>/<id>/`. The folder defaults to the
installation's, `~/.wled_conductor/recordings/<installation>/`; a
recording can go anywhere else (`folder=`), and a relative folder is
under the installation's:

- `frames.npz`: per controller, `frames_<ctrl>` (an `(n, pixels, 3)`
  uint8 array of the frames as sent), `t_<ctrl>` (each frame's arrival,
  in seconds from the start) and `xy_<ctrl>` (each frame pixel's
  position on the view, `NaN` where the view doesn't place it). Frame
  pixel `k` is LED `k * stride`; the LEDs between sampled ones aren't
  stored.
- `recording.json`: everything needed to interpret and replay it (see
  `Recording.meta`). Written last: a directory without one is a
  recording still running, or one cut off, and isn't listed. While a
  recording runs, its frames collect in `frames_<ctrl>.part` files,
  which become `frames.npz` when it stops.

Every folder that holds recordings also holds `index.jsonl`, one row
per recording in it (id, look hash, label, view). A folder is
self-contained: its index describes only its own recordings, and is
rebuilt from their sidecars if it goes missing, so a folder can be
moved, shared or deleted whole.

```json
{"schema": 1, "id": "20261027-203558-123", "installation": "pergola",
 "label": "rain", "started_at": "2026-10-28T03:35:58.123+00:00",
 "seconds": 10.0, "fps": null, "layout": "string",
 "look_hash": "3f9c0a1b2d4e5f60", "repeat": 0,
 "view": {"name": "columns", "strokes": [...]},
 "runs": {"p0.pin16.post": {"ctrl": "p0", "start": 0, "stop": 40}},
 "controllers": {"p0": {"key": "mac:aabbccddeeff", "ver": "16.0.1",
   "led_count": 400, "pixels": 400, "stride": 1, "frames": 190,
   "layout": "string", "segment_names": {"0": "post"},
   "push": {"at": "...", "kind": "sync", "command": {...}},
   "output": {"gamma": {...}, "led": {...}, "buses": [...]},
   "effects": {"Rainbow": {"name": "Rainbow", "params": {"size":
     {"slot": "ix", "label": "Size", "kind": "slider", "max": 255,
      "default": 128}, ...}}}}},
 "states": [{"t": 0.0, "ctrl": "p0", "state": {...}, "hash": "...",
   "look": [{"id": 0, "fx": {...}, "pal": {"key": "Lava", ...,
     "stops": [[0, 0, 0, 0], ...]}, "col": [...],
     "canonical": {"fx": "Rainbow", "relevance": "declared",
       "params": {"speed": 100, "size": 128}, "pal": "Lava", ...}}]}],
 "pushes": [{"t": 4.2, "record": {...}}]}
```

Each segment's `canonical` look keeps only the fields that change what
it renders (see `canonical_look()`), so `look_hash` is the same for the
same look whatever its brightness or dormant settings, and `repeat`
counts the earlier recordings of it in the same folder.

The frames are the live feed: what WLED computed, before color gamma
and the current limiter. `output` holds each controller's settings for
both, so a consumer can tell how far the LEDs differed from it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import time
import warnings
import zipfile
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
"""Where recordings live by default, one folder per installation."""
SCHEMA_VERSION = 1
"""The sidecar schema this version reads and writes."""
SIDECAR = "recording.json"
"""The sidecar's file name in a recording's directory."""
FRAMES = "frames.npz"
"""The frames' file name in a recording's directory."""
INDEX = "index.jsonl"
"""The index's file name in a folder of recordings."""
PART = ".part"
"""The suffix of a controller's frames file while it's being recorded."""
CHUNK_BYTES = 256 * 1024
"""How many bytes of one controller's frames are buffered before they're written."""

logger = logging.getLogger(__name__)


STRUCTURAL_LOOK_FIELDS = ("grp", "spc", "of", "rev", "mi", "bm")
"""Render transforms that are part of a canonical look when set."""


def look_of(device: "Device", state: dict) -> list[dict]:
    """Describe a state's segments as authored, and as they render.

    Ids differ between firmware versions and controllers; names don't.
    Each segment also gets its canonical look (see `canonical_look()`).

    Args:
        device: The controller the state is from, whose catalogs resolve
            its ids.
        state: A state, `State.todict()`-shaped.

    Returns:
        Per segment, `{"id", "fx", "pal", "col", "canonical"}`: `fx` is
        `{"key", "name", "params"}` (`None` when the id doesn't resolve),
        `pal` is `{"key", "name", "kind", "stops"}` (likewise; `stops` are
        the gradient's `[pos, r, g, b]` rows, `None` for the
        state-defined palettes 0-5), `col` the colors as sent.
    """
    ctx = device.diff_context()
    looks = []
    for seg in State.from_json(dict(state)).seg or []:
        effect = _effect_of(device, seg)
        try:
            palette = device.palettes[seg.pal] if device.palettes is not None else None
        except (KeyError, ValueError, TypeError):
            palette = None
        gradient = device.palettes.gradients.get(seg.pal) if palette is not None else None
        looks.append({
            "id": seg.id,
            "fx": None if effect is None else {
                "key": effect.key, "name": effect.wled_name, "params": effect.values,
            },
            "pal": None if palette is None else {
                "key": palette.key, "name": palette.name, "kind": palette.kind,
                "stops": gradient.stops if gradient is not None else None,
            },
            "col": seg.col,
            "canonical": canonical_look(device, seg, ctx),
        })
    return looks


def canonical_look(device: "Device", seg, ctx=None) -> dict:
    """Return the fields of a segment that change what it renders.

    The rest are dropped, using the drift check's own rules
    (`segment_diff.effect_relevance()`, `PALETTE_COLOR_SLOTS` and the
    `lc` light capabilities): effect parameters the effect doesn't use,
    color slots neither the effect nor its palette draws from, the
    palette when the effect uses none, `si` off an audio effect, `cct`
    without a CCT channel. As there, missing metadata keeps a field.
    Brightness (segment and global), names, geometry and transitions
    aren't part of it, so the same look at `bri=1` and at full
    brightness, or on another segment, is the same canonical look.

    Args:
        device: The segment's controller.
        seg: The segment.
        ctx: The device's `DiffContext`. Defaults to
            `device.diff_context()`.

    Returns:
        `{"on": False}` for a segment that's off. Otherwise `"fx"` (the
        effect's key, or `"id:<n>"` when it doesn't resolve),
        `"relevance"` (`"declared"`, `"fallback"` for an effect with no
        metadata, as WLED's UI treats it, or `"unknown"`), `"params"`
        (by parameter name, else by slot), and, where they render,
        `"pal"` (the palette's key), `"col"` (`{slot: color}`), `"si"`,
        `"cct"` and the structural fields that are set.
    """
    from .segment_diff import (
        EFFECT_PARAMS, LC_CCT, LC_RGB, LC_WHITE, PALETTE_COLOR_SLOTS, effect_relevance,
    )

    if seg.on is False:
        return {"on": False}
    ctx = ctx if ctx is not None else device.diff_context()
    fx = seg.fx
    rel = effect_relevance(ctx.effects.get(fx), fx) if isinstance(fx, int) else None
    effect = _effect_of(device, seg)
    names: dict[str, str] = {}
    if effect is not None:
        try:
            names = {p.slot: name for name, p in device.fx.params_of(effect).items()}
        except (TypeError, ValueError):
            pass
    out: dict = {
        "fx": effect.key if effect is not None else f"id:{fx}",
        "relevance": "unknown" if rel is None else "declared" if rel.declared else "fallback",
    }
    params = {}
    for slot in EFFECT_PARAMS:
        value = getattr(seg, slot, None)
        if value is None or (rel is not None and slot not in rel.params):
            continue
        params[names.get(slot, slot)] = bool(value) if slot.startswith("o") else value
    out["params"] = params
    uses_palette = rel is None or rel.palette
    if uses_palette and seg.pal is not None:
        try:
            out["pal"] = device.palettes[seg.pal].key
        except (KeyError, ValueError, TypeError, AttributeError):
            out["pal"] = f"id:{seg.pal}"
    if ctx.capability(seg, LC_RGB | LC_WHITE) is not False and seg.col:
        slots = set(range(len(seg.col))) if rel is None else set(rel.colors)
        if uses_palette and isinstance(seg.pal, int):
            slots |= PALETTE_COLOR_SLOTS.get(seg.pal, set())
        col = {str(i): seg.col[i] for i in sorted(slots) if i < len(seg.col)}
        if col:
            out["col"] = col
    if seg.si is not None and (rel is None or rel.audio is not False):
        out["si"] = seg.si
    if seg.cct is not None and ctx.capability(seg, LC_CCT) is not False:
        out["cct"] = seg.cct
    for name in STRUCTURAL_LOOK_FIELDS:
        value = getattr(seg, name, None)
        if value is not None:
            out[name] = value
    return out


def look_hash(looks: list[dict]) -> str:
    """Return a short hash of segments' canonical looks, by segment id.

    Equal hashes mean the same look; see `canonical_look()`.

    Args:
        looks: `look_of()` output.

    Returns:
        16 hex digits.
    """
    canonical = [[seg["id"], seg["canonical"]] for seg in looks]
    return _hash(canonical)


def _hash(obj) -> str:
    """Return 16 hex digits of a JSON value's SHA-256."""
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _effect_of(device: "Device", seg):
    """Return a segment's effect value, or `None` if it doesn't resolve."""
    try:
        return device.fx.from_segment(seg) if device.fx is not None else None
    except (TypeError, ValueError, KeyError):
        return None


def effect_specs(device: "Device", looks: list[dict]) -> dict:
    """Describe the controls of every effect in some looks, on one controller.

    Args:
        device: The controller.
        looks: `look_of()` outputs' segments.

    Returns:
        `{effect_key: {"name", "params": {name: {"slot", "label",
        "kind", "max", "default"}}}}`, from this controller's firmware.
    """
    specs = {}
    for seg in looks:
        fx = seg.get("fx")
        if fx is None or fx["key"] in specs:
            continue
        try:
            cls = getattr(device.fx, fx["key"])
            params = device.fx.params_of(cls)
        except (AttributeError, TypeError, ValueError):
            continue
        specs[fx["key"]] = {
            "name": fx["name"],
            "params": {
                n: {"slot": p.slot, "label": p.label, "kind": p.kind, "max": p.max, "default": p.default}
                for n, p in params.items()
            },
        }
    return specs


@dataclass
class Recording:
    """One recording on disk: a view's frames, and what produced them.

    Made by `ViewStream.record()`, `Recorder.stop()` and
    `Installation.record_view()`; list them with
    `Installation.recordings()`, or open one with `load()`.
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


def installation_folder(installation: str, root: Optional[Path] = None) -> Path:
    """Return the folder an installation's recordings go in by default.

    Args:
        installation: The installation's name.
        root: The recordings root. Defaults to
            `~/.wled_conductor/recordings/`.

    Returns:
        `<root>/<installation>`.
    """
    return (Path(root) if root is not None else DEFAULT_DIR) / installation


def list_recordings(folder: Path, last: Optional[int] = None) -> Recordings:
    """Return the recordings in one folder, oldest first.

    Only the folder's own recording directories count, not its
    subfolders'. Directories without a readable sidecar are skipped.

    Args:
        folder: The folder.
        last: How many of the newest to return. Defaults to all.

    Returns:
        The recordings.
    """
    folder = Path(folder)
    if not folder.is_dir():
        return Recordings()
    paths = sorted(p for p in folder.iterdir() if (p / SIDECAR).is_file())
    if last is not None:
        paths = paths[-last:] if last > 0 else []
    out = Recordings()
    for p in paths:
        try:
            out.append(Recording.load(p))
        except (OSError, ValueError, KeyError):
            continue
    return out


class Recorder:
    """A recording in progress: frames kept as they arrive, until stopped.

    Made by `ViewStream.start_recording()` (and used by
    `ViewStream.record()`). Frames go to disk in chunks as they arrive,
    so a long recording doesn't fill memory; `stop()` finishes the
    frames file and writes the sidecar last, so the recording's
    directory has a sidecar only once it's complete. While it runs,
    `elapsed`, `frames` and `size` report progress.
    """

    def __init__(self, stream: "ViewStream", path: Path, *, fps: Optional[float], label: Optional[str]):
        """Set up a recorder; `_start()` attaches it to the feeds.

        Args:
            stream: The stream to record.
            path: The recording's directory, which must not exist yet.
            fps: The most frames kept per second per controller, or
                `None` for every frame.
            label: A free-text label stored with it.
        """
        self.stream = stream
        """The stream it records."""
        self.path = path
        """The recording's directory."""
        self.label = label
        """The label it's recorded with, if any."""
        self.fps = fps
        """The most frames kept per second per controller, or `None`."""
        self.started_at: Optional[datetime] = None
        """When it started (UTC)."""
        self.error: Optional[BaseException] = None
        """Why it stopped keeping frames early (a failed write), if it did."""
        self.period = 1 / fps if fps else 0.0
        self.t0 = 0.0
        self.t_end: Optional[float] = None
        ctrls = list(stream.feeds)
        self.counts: dict[str, int] = {c: 0 for c in ctrls}
        self.times: dict[str, list[float]] = {c: [] for c in ctrls}
        self.dropped: dict[str, int] = {c: 0 for c in ctrls}
        # Each controller's frame from just before the start: its size and stride.
        self.first: dict[str, "LiveFrame"] = {}
        self.states: list[dict] = []
        self.pushes: list[dict] = []
        self.start_states: dict[str, dict] = {}
        self.outputs: dict[str, dict] = {}
        self._due: dict[str, float] = {c: 0.0 for c in ctrls}
        self._last_state: dict[str, dict] = {}
        self._buffers: dict[str, bytearray] = {c: bytearray() for c in ctrls}
        self._files: dict = {}
        self._written = 0
        self._result: Optional[Recording] = None
        self._stopping: Optional[asyncio.Future] = None
        # The length record() will stop it at, for "s left"; None when open-ended.
        self._planned: Optional[float] = None

    # -- progress --

    @property
    def running(self) -> bool:
        """Whether it's still keeping frames."""
        return self.t_end is None and self.started_at is not None

    @property
    def elapsed(self) -> float:
        """Seconds recorded so far (all of it, once stopped)."""
        if self.started_at is None:
            return 0.0
        return (self.t_end if self.t_end is not None else time.monotonic()) - self.t0

    @property
    def frames(self) -> dict[str, int]:
        """`{ctrl_name: frames kept so far}`."""
        return dict(self.counts)

    @property
    def size(self) -> int:
        """Bytes of frames kept so far, uncompressed.

        The frames file is compressed when the recording stops, usually
        to a fraction of this.
        """
        return self._written + sum(len(b) for b in self._buffers.values())

    # -- lifecycle --

    def _start(self, outputs: dict[str, dict]) -> None:
        """Create the directory and start keeping frames, state changes and pushes.

        Args:
            outputs: Each controller's gamma and limiter settings.
        """
        self.outputs = outputs
        self.path.mkdir(parents=True, exist_ok=False)
        self.started_at = datetime.now(timezone.utc)
        self.t0 = time.monotonic()
        for ctrl, feed in self.stream.feeds.items():
            if feed.frame is not None:
                self.first[ctrl] = feed.frame
            if feed.state is not None:
                self.on_state(ctrl, feed.state, t=0.0)
                self.start_states[ctrl] = self._last_state[ctrl]
            feed._sinks.add(self)
        self.stream._installation._recorders.add(self)
        self.stream._recorders.add(self)

    def _detach(self) -> None:
        """Stop keeping anything."""
        if self.t_end is None:
            self.t_end = time.monotonic()
        for feed in self.stream.feeds.values():
            feed._sinks.discard(self)
        self.stream._installation._recorders.discard(self)
        self.stream._recorders.discard(self)

    async def stop(self) -> Recording:
        """Stop recording and write it.

        Writes the frames file, then the sidecar, then the folder's index
        row. Calling it again returns the same recording.

        Returns:
            The recording.

        Raises:
            OSError: If writing the frames failed, while recording or
                now; the directory is left without a sidecar.

        Warns:
            RuntimeWarning: For a controller that sent no frames while
                recording (another client may hold its feed), or whose
                frame size changed.
        """
        return await self._stop(stacklevel=3)

    async def _stop(self, *, stacklevel: int, report=None) -> Recording:
        """Stop and write.

        Args:
            stacklevel: Places the warnings on the caller.
            report: Called with each warning's message instead of
                warning, where a warning would reach no one (a server
                handler).
        """
        if self._result is not None:
            return self._result
        if self._stopping is not None:
            return await asyncio.shield(self._stopping)
        self._stopping = asyncio.get_running_loop().create_future()
        try:
            self._detach()
            result = await self._write(stacklevel + 1, report)
        except BaseException as e:
            self._stopping.set_exception(e)
            self._stopping.exception()  # retrieved: a second stop() re-raises it
            raise
        self._result = result
        self._stopping.set_result(result)
        return result

    def abort(self) -> None:
        """Stop recording and delete what it wrote, leaving no recording."""
        self._detach()
        self._close_files()
        if self.path.is_dir() and not (self.path / SIDECAR).exists():
            shutil.rmtree(self.path, ignore_errors=True)

    # -- sinks: the feeds and the installation call these --

    def on_frame(self, ctrl: str, frame: "LiveFrame") -> None:
        """Keep a frame, unless it comes sooner than the frame-rate cap allows."""
        if self.t_end is not None or self.error is not None:
            return
        now = time.monotonic()
        if now < self._due[ctrl]:
            return
        # Keep the cap on average despite jitter; after a gap, start the grid afresh.
        due = self._due[ctrl] + self.period
        self._due[ctrl] = due if due > now else now + self.period
        if _shape(frame) != _shape(self.first.setdefault(ctrl, frame)):
            self.dropped[ctrl] += 1
            return
        buffer = self._buffers[ctrl]
        buffer += frame.pixels.tobytes()
        self.counts[ctrl] += 1
        self.times[ctrl].append(now - self.t0)
        if len(buffer) >= CHUNK_BYTES:
            try:
                self._flush(ctrl)
            except OSError as e:
                self.error = e
                logger.exception("recording %s: writing frames failed; no more frames are kept", self.path)

    def on_state(self, ctrl: str, state: dict, t: Optional[float] = None) -> None:
        """Keep a pushed state, if it changed."""
        if self.t_end is not None:
            return
        state = State.from_json(dict(state)).todict()
        if self._last_state.get(ctrl) == state:
            return
        self._last_state[ctrl] = state
        look = look_of(self.stream._installation._ctrl[ctrl], state)
        self.states.append({
            "t": time.monotonic() - self.t0 if t is None else t,
            "ctrl": ctrl,
            "state": state,
            "look": look,
            "hash": look_hash(look),
        })

    def on_push(self, record: PushRecord) -> None:
        """Keep a push the installation made while recording."""
        if self.t_end is None:
            self.pushes.append({"t": time.monotonic() - self.t0, "record": record.to_json()})

    # -- writing --

    def _flush(self, ctrl: str) -> None:
        """Append a controller's buffered frames to its part file."""
        buffer = self._buffers[ctrl]
        if not buffer:
            return
        f = self._files.get(ctrl)
        if f is None:
            f = self._files[ctrl] = open(self.path / f"frames_{ctrl}{PART}", "ab")
        f.write(buffer)
        f.flush()
        self._written += len(buffer)
        buffer.clear()

    def _close_files(self) -> None:
        """Close the part files."""
        for f in self._files.values():
            f.close()
        self._files = {}

    async def _write(self, stacklevel: int, report=None) -> Recording:
        """Write the frames file, the sidecar and the index row."""
        stream, inst = self.stream, self.stream._installation
        ctrls = list(stream.feeds)
        try:
            for ctrl in ctrls:
                self._flush(ctrl)
        finally:
            self._close_files()
        if self.error is not None:
            raise self.error
        pixels = {c: (self.first[c].pixels.shape[0] if c in self.first else 0) for c in ctrls}
        positions = {
            c: _pixel_positions(stream, c, pixels[c], self.first[c].stride if c in self.first else 1)
            for c in ctrls
        }
        # Compressing a long recording takes a while: off the event loop.
        await asyncio.to_thread(self._write_frames, ctrls, pixels, positions)

        rec_id = self.path.name
        start_hash = _hash({s["ctrl"]: s["hash"] for s in self.states if s["t"] == 0.0})
        last_pushes = _last_pushes(inst, self.start_states)
        controllers: dict[str, dict] = {}
        for ctrl in ctrls:
            device = inst._ctrl[ctrl]
            first = self.first.get(ctrl)
            segments = State.from_json(dict(self.start_states.get(ctrl) or {})).seg or []
            layout, names = inst._live_layout(ctrl, segments)
            controllers[ctrl] = {
                "key": device.device_identity.key,
                "ver": (device.info or {}).get("ver"),
                "led_count": device._led_count(),
                "pixels": pixels[ctrl],
                "stride": first.stride if first is not None else None,
                "width": first.width if first is not None else None,
                "height": first.height if first is not None else None,
                "frames": self.counts[ctrl],
                "dropped": self.dropped[ctrl],
                "layout": layout,
                "segment_names": {str(k): v for k, v in names.items()},
                "push": last_pushes.get(ctrl),
                "output": self.outputs.get(ctrl),
                "effects": effect_specs(
                    device, [seg for s in self.states if s["ctrl"] == ctrl for seg in s["look"]]
                ),
            }
        meta = {
            "schema": SCHEMA_VERSION,
            "id": rec_id,
            "installation": inst.cfg.name,
            "label": self.label,
            "started_at": self.started_at.isoformat(),
            "seconds": round(self.elapsed, 3),
            "fps": self.fps,
            "layout": inst.curr_layout,
            "look_hash": start_hash,
            "repeat": _repeats(self.path.parent, start_hash),
            "view": {"name": stream.name, **stream.view.to_json()},
            "runs": {
                rid: {"ctrl": r.ctrl, "start": r.start, "stop": r.stop}
                for rid, r in stream.runs.items()
            },
            "controllers": controllers,
            "states": self.states,
            "pushes": self.pushes,
        }
        # The sidecar goes last: a directory with one is complete.
        atomic_write_json(self.path / SIDECAR, meta)
        _index_append(self.path.parent, {"id": rec_id, "look_hash": start_hash, "label": self.label, "view": stream.name})
        logger.info(
            "recording written: %s (%.1f s, frames %s)",
            self.path, self.elapsed, ", ".join(f"{c}: {n}" for c, n in self.counts.items()),
        )
        problems = []
        empty = [c for c in ctrls if not self.counts[c]]
        if empty:
            problems.append(
                f"record(): no frames from {empty} -- another client (an open Peek?) may "
                "hold the feed."
            )
        dropped = {c: n for c, n in self.dropped.items() if n}
        if dropped:
            problems.append(f"record(): frames whose size changed mid-recording were left out: {dropped}")
        for message in problems:
            if report is not None:
                report(message)
            else:
                warnings.warn(message, RuntimeWarning, stacklevel=stacklevel)
        return Recording(self.path, json.loads(json.dumps(meta)))

    def _write_frames(self, ctrls: list[str], pixels: dict[str, int], positions: dict[str, np.ndarray]) -> None:
        """Assemble `frames.npz` from the part files, a block at a time.

        The file is what `np.savez_compressed()` writes, built without
        holding every frame in memory; the part files are removed after.
        """
        target = self.path / FRAMES
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for ctrl in ctrls:
                part = self.path / f"frames_{ctrl}{PART}"
                header = {"descr": "|u1", "fortran_order": False, "shape": (self.counts[ctrl], pixels[ctrl], 3)}
                with zf.open(f"frames_{ctrl}.npy", "w", force_zip64=True) as out:
                    np.lib.format.write_array_header_1_0(out, header)
                    if part.exists():
                        with open(part, "rb") as src:
                            shutil.copyfileobj(src, out, 1 << 20)
                for name, array in (
                    (f"t_{ctrl}", np.asarray(self.times[ctrl], dtype=float)),
                    (f"xy_{ctrl}", positions[ctrl]),
                ):
                    with zf.open(f"{name}.npy", "w", force_zip64=True) as out:
                        np.lib.format.write_array(out, array, allow_pickle=False)
        for ctrl in ctrls:
            (self.path / f"frames_{ctrl}{PART}").unlink(missing_ok=True)


async def start_recording(
    stream: "ViewStream",
    *,
    fps: Optional[float] = None,
    label: Optional[str] = None,
    folder: Path,
) -> Recorder:
    """Start recording a running stream; `Recorder.stop()` writes it.

    `ViewStream.start_recording()` is the public entry point; see it for
    details.

    Args:
        stream: The running stream.
        fps: The most frames kept per second per controller.
        label: A free-text label stored with it.
        folder: The folder the recording's directory goes in.

    Returns:
        The recorder, already recording.
    """
    inst = stream._installation
    ctrls = list(stream.feeds)
    await stream.wait_for_frames()
    # Fetched before recording: WLED sends no live frame while a request is in flight.
    outputs = dict(zip(ctrls, await asyncio.gather(*(_output_settings(inst._ctrl[c]) for c in ctrls))))
    now = datetime.now(timezone.utc).astimezone()
    rec_id = f"{now:%Y%m%d-%H%M%S}-{now.microsecond // 1000:03d}"
    recorder = Recorder(stream, Path(folder) / rec_id, fps=fps, label=label)
    recorder._start(outputs)
    logger.info("recording started: %s", recorder.path)
    return recorder


async def record(
    stream: "ViewStream",
    seconds: float,
    *,
    fps: Optional[float] = None,
    label: Optional[str] = None,
    folder: Path,
) -> Recording:
    """Record a running stream for a while and write it to disk.

    `ViewStream.record()` is the public entry point; see it for details.

    Args:
        stream: The running stream.
        seconds: How long to record.
        fps: The most frames kept per second per controller.
        label: A free-text label stored with it.
        folder: The folder the recording's directory goes in.

    Returns:
        The recording.
    """
    recorder = await start_recording(stream, fps=fps, label=label, folder=folder)
    recorder._planned = seconds
    try:
        await asyncio.sleep(seconds)
    except BaseException:
        recorder.abort()
        raise
    # 1: here, 2: ViewStream.record(), 3: its caller.
    return await recorder._stop(stacklevel=3)


def _index_rows(folder: Path) -> list[dict]:
    """Return a folder's recording index, building it if missing.

    The index (`index.jsonl`, one row per recording in the folder: id,
    look hash, label, view) lets `repeat` be counted without reading
    every sidecar.
    """
    index = folder / INDEX
    if not index.is_file():
        rows = [
            {"id": r.id, "look_hash": r.meta.get("look_hash"), "label": r.label, "view": r.meta["view"]["name"]}
            for r in list_recordings(folder)
        ]
        if rows:
            index.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return rows
    rows = []
    for line in index.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def _repeats(folder: Path, look: str) -> int:
    """Return how many earlier recordings in a folder have the same canonical look."""
    return sum(1 for row in _index_rows(folder) if row.get("look_hash") == look)


def _index_append(folder: Path, row: dict) -> None:
    """Add a finished recording to its folder's index."""
    with open(folder / INDEX, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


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
