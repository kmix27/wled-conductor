"""A live spatial view: what every controller shows, laid out physically.

A `View` is a set of strokes. Each `Stroke` is a straight line in drawing
coordinates bound to one physical run (see `runs`), drawn from the run's
first LED to its last; the run's LEDs sit evenly spaced along it. Views
bind to runs, never to segments, so one view serves every layout: each
capture overlays whichever segments are live at the time.

Views are user data, kept in the installation config under `"views"`:

```json
"views": {
  "columns": {
    "strokes": [
      {"run": "t0.pin0.trunk", "start": [0, 0], "end": [0, 40]},
      {"run": "t0.pin0.mid_branch", "start": [0, 40], "end": [0, 80]}
    ]
  }
}
```

`Installation.generate_view()` lays a uniform installation out as
columns; `Installation.capture_view()` reads one live frame from every
controller in the view, and `ViewCapture.plot()` draws it.

The frames come from WLED's WebSocket live feed (the same one the WLED
UI's Peek shows). The firmware sends every LED only up to a size limit;
above it, it sends every `stride`-th LED (`LiveFrame.stride`). The LEDs
in between are drawn in colors interpolated from their sampled
neighbors, and smaller, so they read as not sampled.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

import numpy as np

from wled_conductor.runs import Run

if TYPE_CHECKING:
    from matplotlib.axes import Axes

    from wled_conductor.models import Segment


class LiveFeedTimeout(TimeoutError):
    """No live frame arrived from a controller in time.

    WLED sends its live feed to one client at a time, so a WLED UI with
    Peek open can hold it.
    """


# --- the view model ------------------------------------------------------------


@dataclass
class Stroke:
    """A straight line in drawing coordinates bound to one run."""

    run: str
    """The run's id (`Run.id`), e.g. `"t0.pin0.trunk"`."""
    start: tuple[float, float]
    """Where the run's first (lowest-index) LED end of the line is."""
    end: tuple[float, float]
    """Where the run's last LED end of the line is."""

    def positions(self, n: int) -> np.ndarray:
        """Return the drawing positions of `n` LEDs evenly spaced along it.

        Each LED sits at the middle of its share of the line, so strokes
        joined end to end keep an even spacing across the joint.

        Args:
            n: The number of LEDs.

        Returns:
            An `(n, 2)` array of `(x, y)` positions, first LED first.
        """
        t = (np.arange(n) + 0.5) / n
        p0, p1 = np.asarray(self.start, float), np.asarray(self.end, float)
        return p0 + t[:, None] * (p1 - p0)

    def point_at(self, fraction: float) -> np.ndarray:
        """Return the point a fraction of the way from `start` to `end`.

        Args:
            fraction: 0 for `start`, 1 for `end`.

        Returns:
            The `(x, y)` point.
        """
        p0, p1 = np.asarray(self.start, float), np.asarray(self.end, float)
        return p0 + fraction * (p1 - p0)

    def to_json(self) -> dict:
        """Return the file shape.

        Returns:
            `{"run": ..., "start": [x, y], "end": [x, y]}`.
        """
        return {"run": self.run, "start": list(self.start), "end": list(self.end)}

    @classmethod
    def from_json(cls, obj: Any, where: str) -> "Stroke":
        """Build a stroke from its file shape.

        Args:
            obj: The stroke object.
            where: Location for error messages.

        Returns:
            The stroke.

        Raises:
            ValueError: If keys are missing, unknown or the wrong type.
        """
        if not isinstance(obj, dict):
            raise ValueError(f"{where}: a stroke must be an object, got {type(obj).__name__}")
        unknown = sorted(set(obj) - {"run", "start", "end"})
        if unknown:
            raise ValueError(f"{where}: unknown key(s) {unknown} (\"run\", \"start\", \"end\" only)")
        if not isinstance(obj.get("run"), str) or not obj["run"]:
            raise ValueError(f"{where}: \"run\" must be a non-empty string")
        points = []
        for key in ("start", "end"):
            p = obj.get(key)
            if (
                not isinstance(p, list)
                or len(p) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in p)
            ):
                raise ValueError(f"{where} ({obj['run']!r}): \"{key}\" must be [x, y]")
            points.append((p[0], p[1]))
        return cls(obj["run"], points[0], points[1])


@dataclass
class View:
    """A drawing of the installation: strokes bound to physical runs."""

    strokes: list[Stroke] = field(default_factory=list)
    """The strokes, in drawing order."""

    @classmethod
    def columns(cls, runs: list[Run], *, spacing: float = 8.0) -> "View":
        """Lay every bus out as a vertical column, split into its runs.

        Each bus becomes a column with its data-in end at the bottom and
        one LED per unit of height; its runs are stacked in index order.
        Columns are `spacing` apart in the order given, with an extra
        `spacing` between controllers. Use it for an installation of
        parallel strings (a tree's, a fence's), where columns are the
        honest picture.

        Args:
            runs: The runs to lay out, grouped by controller and bus as
                `Installation.runs()` returns them.
            spacing: The distance between columns, in LEDs.

        Returns:
            The view.
        """
        strokes = []
        x = -spacing
        prev_ctrl, prev_bus = None, None
        for run in runs:
            if (run.ctrl, run.bus) != (prev_ctrl, prev_bus):
                x += spacing * (2 if prev_ctrl not in (None, run.ctrl) else 1)
                prev_ctrl, prev_bus = run.ctrl, run.bus
            y0 = float(run.local_start)
            strokes.append(Stroke(run.id, (x, y0), (x, y0 + run.len)))
        return cls(strokes)

    def to_json(self) -> dict:
        """Return the file shape.

        Returns:
            `{"strokes": [...]}`.
        """
        return {"strokes": [s.to_json() for s in self.strokes]}

    @classmethod
    def from_json(cls, obj: Any, where: str) -> "View":
        """Build a view from its file shape.

        Args:
            obj: The view object.
            where: Location for error messages.

        Returns:
            The view.

        Raises:
            ValueError: If the object is malformed, or binds a run twice.
        """
        if not isinstance(obj, dict) or not isinstance(obj.get("strokes"), list):
            raise ValueError(f"{where}: a view must be an object with a \"strokes\" list")
        unknown = sorted(set(obj) - {"strokes"})
        if unknown:
            raise ValueError(f"{where}: unknown key(s) {unknown} (\"strokes\" only)")
        strokes = [Stroke.from_json(s, f"{where}.strokes[{i}]") for i, s in enumerate(obj["strokes"])]
        seen: set[str] = set()
        for s in strokes:
            if s.run in seen:
                raise ValueError(f"{where}: run {s.run!r} is bound to more than one stroke")
            seen.add(s.run)
        return cls(strokes)


# --- live frames ---------------------------------------------------------------


@dataclass(frozen=True)
class LiveFrame:
    """One frame of a controller's WebSocket live feed."""

    led_count: int
    """The controller's total LED count."""
    pixels: np.ndarray
    """The sent colors, an `(n, 3)` array of 0-255 RGB.

    Frame pixel `k` is LED `k * stride`.
    """
    width: Optional[int] = None
    """Frame width in pixels, for a 2D (matrix) frame."""
    height: Optional[int] = None
    """Frame height in pixels, for a 2D (matrix) frame."""

    @classmethod
    def parse(cls, data: bytes, led_count: int) -> "LiveFrame":
        """Parse one binary live-feed message.

        The message is `b"L"`, a version byte (1 for 1D; 2 for 2D, then
        a width and a height byte), then one RGB triplet per pixel.

        Args:
            data: The binary WebSocket message.
            led_count: The controller's total LED count (`info.leds.count`).

        Returns:
            The frame.

        Raises:
            ValueError: If the message isn't a live frame.
        """
        if len(data) < 2 or data[0:1] != b"L" or data[1] not in (1, 2):
            raise ValueError(f"not a WLED live frame (starts {data[:2]!r})")
        width = height = None
        pos = 2
        if data[1] == 2:
            if len(data) < 4:
                raise ValueError("2D live frame is missing its size bytes")
            width, height = data[2], data[3]
            pos = 4
        body = data[pos:]
        n = len(body) // 3
        if n == 0:
            raise ValueError("live frame has no pixels")
        pixels = np.frombuffer(body[: n * 3], dtype=np.uint8).reshape(n, 3)
        return cls(led_count, pixels, width, height)

    @property
    def stride(self) -> int:
        """How many LEDs each frame pixel stands for; 1 when all are sent.

        Worked out from this frame, since the firmware's size limit
        varies by build.
        """
        return max(1, round(self.led_count / len(self.pixels)))

    def led_colors(self, indices: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Return the colors of global LED indices, and which were sent.

        An LED between two sampled ones gets a color interpolated
        between them; past the last sample, the last sample's color.

        Args:
            indices: Global LED indices.

        Returns:
            `(colors, sampled)`: an `(n, 3)` float array of 0-255 RGB and
            a boolean array, true where the LED itself was sent.
        """
        indices = np.asarray(indices, dtype=int)
        stride = self.stride
        last = len(self.pixels) - 1
        k = np.clip(indices // stride, 0, last)
        k_next = np.clip(k + 1, 0, last)
        frac = np.where(k_next > k, (indices - k * stride) / stride, 0.0)
        frac = np.clip(frac, 0.0, 1.0)
        lo = self.pixels[k].astype(float)
        hi = self.pixels[k_next].astype(float)
        colors = lo + frac[:, None] * (hi - lo)
        sampled = (indices % stride == 0) & (indices // stride <= last)
        return colors, sampled


# --- a captured view -----------------------------------------------------------


@dataclass
class ViewCapture:
    """One live frame per controller, placed on a view."""

    name: str
    """The view's name."""
    view: View
    """The view."""
    runs: dict[str, Run]
    """Every run the view's strokes bind, by id."""
    frames: dict[str, LiveFrame]
    """`{ctrl_name: frame}`."""
    segments: dict[str, list["Segment"]]
    """`{ctrl_name: [Segment, ...]}`: the live segments at capture time."""
    layouts: dict[str, Optional[str]] = field(default_factory=dict)
    """`{ctrl_name: layout name}`, `None` where none is known to be live."""
    names: dict[str, dict[int, str]] = field(default_factory=dict)
    """`{ctrl_name: {segment_id: name}}` from the applied layout.

    Labels use these first, then the segment's own WLED name.
    """

    def leds(self) -> dict[str, np.ndarray]:
        """Return every LED the view places, with position and color.

        Returns:
            Parallel arrays: `"ctrl"` (controller names), `"index"`
            (global LED index), `"xy"` (`(n, 2)` positions), `"rgb"`
            (`(n, 3)` 0-255 colors) and `"sampled"` (whether the LED
            itself was in the frame, rather than interpolated).
        """
        ctrls, idx, xy, rgb, sampled = [], [], [], [], []
        for stroke in self.view.strokes:
            run = self.runs.get(stroke.run)
            if run is None or run.ctrl not in self.frames:
                continue
            indices = np.arange(run.start, run.stop)
            colors, was_sent = self.frames[run.ctrl].led_colors(indices)
            ctrls.extend([run.ctrl] * run.len)
            idx.append(indices)
            xy.append(stroke.positions(run.len))
            rgb.append(colors)
            sampled.append(was_sent)
        if not idx:
            return {
                "ctrl": np.array([], dtype=object),
                "index": np.array([], dtype=int),
                "xy": np.zeros((0, 2)),
                "rgb": np.zeros((0, 3)),
                "sampled": np.array([], dtype=bool),
            }
        return {
            "ctrl": np.array(ctrls, dtype=object),
            "index": np.concatenate(idx),
            "xy": np.concatenate(xy),
            "rgb": np.concatenate(rgb),
            "sampled": np.concatenate(sampled),
        }

    def segment_labels(self) -> list[tuple[str, str, np.ndarray, float]]:
        """Return where each live segment's name goes on the view.

        A segment spread over several strokes is labeled once, on the
        stroke holding most of it.

        Returns:
            `[(ctrl, name, (x, y), angle_degrees), ...]`, the angle
            along the stroke and kept upright.
        """
        out = []
        for ctrl, segs in self.segments.items():
            for seg in segs:
                if seg.start is None or seg.stop is None or seg.stop <= seg.start:
                    continue
                best = None
                for stroke in self.view.strokes:
                    run = self.runs.get(stroke.run)
                    if run is None or run.ctrl != ctrl:
                        continue
                    lo, hi = max(seg.start, run.start), min(seg.stop, run.stop)
                    if hi > lo and (best is None or hi - lo > best[0]):
                        mid = ((lo + hi) / 2 - run.start) / run.len
                        best = (hi - lo, stroke, mid)
                if best is None:
                    continue
                _, stroke, mid = best
                name = self.names.get(ctrl, {}).get(seg.id) or seg.n or f"{ctrl} seg {seg.id}"
                out.append((ctrl, name, stroke.point_at(mid), _upright_angle(stroke)))
        return out

    def segment_edges(self) -> list[tuple[np.ndarray, np.ndarray]]:
        """Return the tick lines marking each live segment's two ends.

        Returns:
            `[(point_a, point_b), ...]`: short lines across the stroke,
            between the last LED before the edge and the first after it.
        """
        ticks = []
        done: set[tuple[str, str, int]] = set()
        for ctrl, segs in self.segments.items():
            edges = sorted(
                {e for s in segs if s.start is not None and s.stop is not None for e in (s.start, s.stop)}
            )
            for stroke in self.view.strokes:
                run = self.runs.get(stroke.run)
                if run is None or run.ctrl != ctrl:
                    continue
                p0, p1 = np.asarray(stroke.start, float), np.asarray(stroke.end, float)
                length = float(np.hypot(*(p1 - p0)))
                if length == 0:
                    continue
                normal = np.array([-(p1 - p0)[1], (p1 - p0)[0]]) / length
                half = 1.5 * length / run.len
                for edge in edges:
                    if run.start <= edge <= run.stop and (ctrl, stroke.run, edge) not in done:
                        done.add((ctrl, stroke.run, edge))
                        centre = stroke.point_at((edge - run.start) / run.len)
                        ticks.append((centre - half * normal, centre + half * normal))
        return ticks

    def plot(self, ax: Optional["Axes"] = None, *, labels: bool = True, size: float = 12.0) -> "Axes":
        """Draw the capture with matplotlib.

        Sampled LEDs are full-size dots; interpolated ones are smaller.
        Segment edges are ticks across the strokes, and each segment's
        name sits beside it. The title names the view, then each
        controller's layout and stride.

        Args:
            ax: The axes to draw on. Defaults to a new figure's.
            labels: Whether to draw segment names.
            size: The marker area of a sampled LED, in points squared.

        Returns:
            The axes.

        Raises:
            ImportError: If matplotlib isn't installed (the `plot`
                extra).
        """
        import matplotlib.pyplot as plt
        from matplotlib.collections import LineCollection

        leds = self.leds()
        xy = leds["xy"] if len(leds["xy"]) else np.zeros((1, 2))
        # Room for labels and ticks: a share of the longer side, so a flat view gets some too.
        pad = 0.06 * max(float(np.ptp(xy, axis=0).max()), 10.0)
        lo, hi = xy.min(axis=0) - pad, xy.max(axis=0) + pad
        if ax is None:
            width = 12.0
            aspect = (hi[1] - lo[1]) / (hi[0] - lo[0])
            _, ax = plt.subplots(figsize=(width, min(max(width * aspect, 3.0), 16.0)))
        ax.set_facecolor("#111111")
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])

        colors = leds["rgb"] / 255.0
        for mask, s in ((~leds["sampled"], size * 0.35), (leds["sampled"], size)):
            if mask.any():
                ax.scatter(
                    leds["xy"][mask, 0],
                    leds["xy"][mask, 1],
                    s=s,
                    c=colors[mask],
                    edgecolors="#444444",
                    linewidths=0.3,
                )

        ticks = self.segment_edges()
        if ticks:
            ax.add_collection(LineCollection(ticks, colors="#bbbbbb", linewidths=0.8))
        if labels:
            for _, name, (x, y), angle in self.segment_labels():
                # Beside the stroke, not on it: offset along the upright text's "up".
                up = math.radians(angle + 90)
                ax.annotate(
                    name,
                    (x, y),
                    xytext=(8 * math.cos(up), 8 * math.sin(up)),
                    textcoords="offset points",
                    rotation=angle,
                    rotation_mode="anchor",
                    ha="center",
                    va="center",
                    fontsize=7,
                    color="#dddddd",
                )

        parts = []
        for ctrl, frame in self.frames.items():
            layout = self.layouts.get(ctrl) or "no known layout"
            sent = "every LED" if frame.stride == 1 else f"every {_ordinal(frame.stride)} LED"
            parts.append(f"{ctrl}: {layout}, {sent} sent")
        ax.set_title(f"{self.name}\n" + "; ".join(parts), fontsize=9)
        ax.set_xlim(lo[0], hi[0])
        ax.set_ylim(lo[1], hi[1])
        return ax


def check_segment_order(state: dict, ctrl: str) -> None:
    """Warn when a ledmap puts segments out of physical order.

    Args:
        state: The controller's `/json` state.
        ctrl: The controller's name, for the message.

    Warns:
        RuntimeWarning: If a ledmap is active (`state.ledmap` non-zero).
    """
    if state.get("ledmap"):
        warnings.warn(
            f"{ctrl}: ledmap {state['ledmap']} is active, so segment labels "
            "and edges are placed by mapped index, not physical position.",
            RuntimeWarning,
            stacklevel=3,
        )


def _upright_angle(stroke: Stroke) -> float:
    """Return a stroke's angle in degrees, turned to read left to right."""
    dx, dy = np.asarray(stroke.end, float) - np.asarray(stroke.start, float)
    angle = math.degrees(math.atan2(dy, dx))
    if angle > 90:
        angle -= 180
    elif angle <= -90:
        angle += 180
    return angle


def _ordinal(n: int) -> str:
    """Return `n` as an ordinal: `2nd`, `3rd`, `11th`."""
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"
