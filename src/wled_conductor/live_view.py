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
columns, `Installation.bind_view()` binds a drawing's lines to runs
(`ViewBinding`), and `ViewEdit` edits a view's strokes in place (the
browser page's editing); `Installation.capture_view()` reads one live
frame from every controller in the view, and `ViewCapture.plot()`
draws it.

The frames come from WLED's WebSocket live feed (the same one the WLED
UI's Peek shows). The firmware sends every LED only up to a size limit;
above it, it sends every `stride`-th LED (`LiveFrame.stride`). The LEDs
in between are drawn in colors interpolated from their sampled
neighbors, and smaller, so they read as not sampled.
"""

from __future__ import annotations

import math
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union
from xml.etree import ElementTree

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


# --- drawings ------------------------------------------------------------------

Line = tuple[tuple[float, float], tuple[float, float]]


@dataclass
class Drawing:
    """Straight lines drawn for a view, not yet bound to runs.

    Draw one line per run, in any tool, from SVG or code; corners, gaps
    and lengths are up to you. `Installation.bind_view()` then binds
    each line to the run it shows and makes a `View`. A line's own
    direction doesn't matter: binding picks which end is the run's start.
    """

    lines: list[Line] = field(default_factory=list)
    """The lines, `((x0, y0), (x1, y1))` each, y pointing up."""

    @classmethod
    def from_svg(cls, source: Union[str, Path]) -> "Drawing":
        """Read the straight lines out of an SVG file.

        Takes `<line>`, `<polyline>`, `<polygon>`, `<rect>` and `<path>`
        elements, applying their transforms; every straight piece becomes
        one line, so a polyline drawn around a corner gives two. A curve
        in a path becomes the straight line between its ends. Elements
        under `<defs>` are skipped. The y axis is flipped, so the drawing
        isn't upside down.

        Args:
            source: The SVG file's path, or its text.

        Returns:
            The drawing.

        Raises:
            ValueError: If the SVG can't be parsed or has no lines.

        Warns:
            RuntimeWarning: Once per file that has curves, which are
                straightened.
        """
        text = str(source)
        if not text.lstrip().startswith("<"):
            text = Path(source).read_text()
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError as e:
            raise ValueError(f"not a readable SVG: {e}") from None
        lines: list[Line] = []
        curved = _collect_svg_lines(root, _IDENTITY, lines)
        if not lines:
            raise ValueError("the SVG has no straight lines to bind")
        if curved:
            warnings.warn(
                f"{curved} curve(s) in the SVG were straightened; a stroke is a "
                "straight line from its first LED to its last.",
                RuntimeWarning,
                stacklevel=2,
            )
        return cls([((a[0], -a[1]), (b[0], -b[1])) for a, b in lines])


_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _local(tag: str) -> str:
    """Return an XML tag without its namespace."""
    return tag.rsplit("}", 1)[-1]


def _matmul(m: tuple, n: tuple) -> tuple:
    """Compose two SVG affine matrices `(a, b, c, d, e, f)`: `m` then `n`."""
    a, b, c, d, e, f = m
    a2, b2, c2, d2, e2, f2 = n
    return (
        a * a2 + c * b2,
        b * a2 + d * b2,
        a * c2 + c * d2,
        b * c2 + d * d2,
        a * e2 + c * f2 + e,
        b * e2 + d * f2 + f,
    )


def _apply(m: tuple, p: tuple) -> tuple[float, float]:
    """Apply an SVG affine matrix to a point."""
    a, b, c, d, e, f = m
    return (a * p[0] + c * p[1] + e, b * p[0] + d * p[1] + f)


def _parse_transform(text: Optional[str]) -> tuple:
    """Parse an SVG `transform` attribute into one matrix."""
    m = _IDENTITY
    for name, args in re.findall(r"(\w+)\s*\(([^)]*)\)", text or ""):
        v = [float(x) for x in _NUMBER.findall(args)]
        if name == "matrix" and len(v) == 6:
            t = tuple(v)
        elif name == "translate" and v:
            t = (1, 0, 0, 1, v[0], v[1] if len(v) > 1 else 0)
        elif name == "scale" and v:
            t = (v[0], 0, 0, v[1] if len(v) > 1 else v[0], 0, 0)
        elif name == "rotate" and v:
            r = math.radians(v[0])
            t = (math.cos(r), math.sin(r), -math.sin(r), math.cos(r), 0, 0)
            if len(v) == 3:
                t = _matmul(_matmul((1, 0, 0, 1, v[1], v[2]), t), (1, 0, 0, 1, -v[1], -v[2]))
        elif name == "skewX" and v:
            t = (1, 0, math.tan(math.radians(v[0])), 1, 0, 0)
        elif name == "skewY" and v:
            t = (1, math.tan(math.radians(v[0])), 0, 1, 0, 0)
        else:
            continue
        m = _matmul(m, t)
    return m


def _collect_svg_lines(el, parent: tuple, out: list) -> int:
    """Append an element's straight lines, transformed; recurse.

    Returns:
        The number of curves straightened.
    """
    tag = _local(el.tag)
    if tag in ("defs", "clipPath", "mask", "symbol", "marker", "pattern"):
        return 0
    m = _matmul(parent, _parse_transform(el.get("transform")))
    pieces: list = []
    curved = 0

    def num(key):
        return float(_NUMBER.match(el.get(key, "0")).group())

    if tag == "line":
        pieces = [((num("x1"), num("y1")), (num("x2"), num("y2")))]
    elif tag in ("polyline", "polygon"):
        v = [float(x) for x in _NUMBER.findall(el.get("points", ""))]
        pts = list(zip(v[0::2], v[1::2]))
        if tag == "polygon" and len(pts) > 2:
            pts.append(pts[0])
        pieces = list(zip(pts, pts[1:]))
    elif tag == "rect":
        x, y, w, h = num("x"), num("y"), num("width"), num("height")
        pts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]
        pieces = list(zip(pts, pts[1:]))
    elif tag == "path":
        pieces, curved = _path_lines(el.get("d", ""))
    for a, b in pieces:
        if a != b:
            out.append((_apply(m, a), _apply(m, b)))
    for child in el:
        curved += _collect_svg_lines(child, m, out)
    return curved


# Arguments per SVG path command.
_PATH_ARGS = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}


def _path_lines(d: str) -> tuple[list, int]:
    """Return a path's pieces as straight lines, and its curve count."""
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|" + _NUMBER.pattern, d)
    pieces = []
    curved = 0
    pos = start = (0.0, 0.0)
    i = 0
    cmd = None
    while i < len(tokens):
        if tokens[i].isalpha():
            cmd = tokens[i]
            i += 1
        if cmd is None:
            break
        upper = cmd.upper()
        n = _PATH_ARGS[upper]
        if upper == "Z":
            if pos != start:
                pieces.append((pos, start))
            pos = start
            cmd = None
            continue
        args = [float(t) for t in tokens[i : i + n]]
        if len(args) < n:
            break
        i += n
        rel = cmd.islower()
        if upper == "H":
            end = (args[0] + (pos[0] if rel else 0), pos[1])
        elif upper == "V":
            end = (pos[0], args[0] + (pos[1] if rel else 0))
        else:
            end = (args[-2] + (pos[0] if rel else 0), args[-1] + (pos[1] if rel else 0))
        if upper == "M":
            start = end
            # Further pairs after a moveto are linetos.
            cmd = "l" if rel else "L"
        else:
            pieces.append((pos, end))
            curved += upper in ("C", "S", "Q", "T", "A")
        pos = end
    return pieces, curved


# --- binding -------------------------------------------------------------------


class ViewBinding:
    """Bind a drawing's lines to runs, one run at a time.

    The logic behind `Installation.bind_view()`'s widget, usable on its
    own: `current` is the next run to bind (runs in the order given,
    normally each bus from its data-in end), `pick()` turns a click into
    a line and the end the run starts from, and `bind()` records it.
    """

    def __init__(self, drawing: Drawing, runs: list[Run], *, kept: list[Stroke] = ()):
        """Start binding.

        Args:
            drawing: The lines to bind.
            runs: The runs to bind them to, in binding order.
            kept: Strokes already placed, kept in the view as they are
                (when binding the lines a `ViewEdit` added to a view).
        """
        self.drawing = drawing
        """The lines being bound."""
        self.runs = list(runs)
        """Every run, in binding order."""
        self.kept = list(kept)
        """Strokes already placed: `view()` starts with them."""
        self.bound: dict[str, tuple[int, int]] = {}
        """`{run_id: (line_index, start_end)}`, `start_end` 0 or 1: which
        of the line's two points the run's first LED is at."""
        self.skipped: set[str] = set()
        """Run ids passed over with `skip()`."""
        self._done: list[str] = []

    @property
    def current(self) -> Optional[Run]:
        """The next run to bind; `None` once every run is bound or skipped."""
        for run in self.runs:
            if run.id not in self.bound and run.id not in self.skipped:
                return run
        return None

    @property
    def free_lines(self) -> list[int]:
        """Indices of the lines no run is bound to yet."""
        used = {line for line, _ in self.bound.values()}
        return [i for i in range(len(self.drawing.lines)) if i not in used]

    def pick(self, x: float, y: float) -> Optional[tuple[int, int]]:
        """Find the free line nearest a clicked point, and its nearer end.

        Args:
            x: The click's x, in drawing coordinates.
            y: The click's y, in drawing coordinates.

        Returns:
            `(line_index, start_end)`, or `None` if no free line is
            within 5% of the drawing's size of the point.
        """
        lines = self.drawing.lines
        if not lines:
            return None
        pts = np.array([p for line in lines for p in line], dtype=float)
        tolerance = 0.05 * max(float(np.ptp(pts, axis=0).max()), 1.0)
        best = None
        q = np.array([x, y], dtype=float)
        for i in self.free_lines:
            a, b = (np.asarray(p, dtype=float) for p in lines[i])
            ab = b - a
            t = 0.0 if not ab.any() else float(np.clip(np.dot(q - a, ab) / np.dot(ab, ab), 0, 1))
            dist = float(np.hypot(*(a + t * ab - q)))
            if dist <= tolerance and (best is None or dist < best[0]):
                best = (dist, i, 0 if t <= 0.5 else 1)
        return None if best is None else (best[1], best[2])

    def bind(self, line: int, start_end: int = 0) -> Stroke:
        """Bind the current run to a line.

        Args:
            line: The line's index in the drawing.
            start_end: Which of the line's points the run's first LED
                is at: 0 for the first, 1 for the second.

        Returns:
            The stroke the binding makes.

        Raises:
            ValueError: If every run is done, the line is taken or out of
                range, or `start_end` isn't 0 or 1.
        """
        run = self.current
        if run is None:
            raise ValueError("every run is already bound or skipped")
        if line not in self.free_lines:
            raise ValueError(f"line {line} is already bound or doesn't exist")
        if start_end not in (0, 1):
            raise ValueError(f"start_end must be 0 or 1, got {start_end!r}")
        self.bound[run.id] = (line, start_end)
        self._done.append(run.id)
        return self._stroke(run.id)

    def skip(self) -> None:
        """Pass over the current run: it won't be in the view.

        Raises:
            ValueError: If every run is done.
        """
        run = self.current
        if run is None:
            raise ValueError("every run is already bound or skipped")
        self.skipped.add(run.id)
        self._done.append(run.id)

    def undo(self) -> Optional[str]:
        """Undo the last bind or skip; that run becomes current again.

        Returns:
            The run id undone, or `None` if there was nothing to undo.
        """
        if not self._done:
            return None
        run_id = self._done.pop()
        self.bound.pop(run_id, None)
        self.skipped.discard(run_id)
        return run_id

    def problems(self) -> list[str]:
        """Return what would leave the view incomplete, in words.

        Returns:
            One line each for skipped runs, runs still to bind and lines
            no run is bound to; empty when every run and line is bound.
        """
        out = []
        if self.skipped:
            out.append(f"skipped, so not in the view: {sorted(self.skipped)}")
        pending = [r.id for r in self.runs if r.id not in self.bound and r.id not in self.skipped]
        if pending:
            out.append(f"not bound yet: {pending}")
        if self.free_lines:
            out.append(f"lines with no run: {self.free_lines}")
        return out

    def view(self) -> View:
        """Return the view the bindings make so far: `kept`, then by run order."""
        return View([*self.kept, *(self._stroke(r.id) for r in self.runs if r.id in self.bound)])

    def _stroke(self, run_id: str) -> Stroke:
        """Return the stroke for a bound run."""
        line, start_end = self.bound[run_id]
        a, b = self.drawing.lines[line]
        return Stroke(run_id, b if start_end else a, a if start_end else b)


# --- editing -------------------------------------------------------------------


class EditChanged(ValueError):
    """An edit was made on a step that's no longer current.

    Raised when the `step` an edit was made on is behind the
    `ViewEdit`'s, so an edit made on an old picture of the view (another
    tab changed it meanwhile) can't move or delete the wrong line.
    """


@dataclass
class DraftLine:
    """One line of a view being edited: a stroke, or a line with no run yet."""

    start: tuple[float, float]
    """Where the run's first LED is; either end, for a line with no run."""
    end: tuple[float, float]
    """Where the run's last LED is."""
    run: Optional[str] = None
    """The run's id; `None` for a line not bound to a run yet."""

    def to_json(self) -> dict:
        """Return the wire shape.

        Returns:
            `{"run": ..., "start": [x, y], "end": [x, y]}`, `run` `None`
            for a line with no run.
        """
        return {"run": self.run, "start": list(self.start), "end": list(self.end)}


class ViewEdit:
    """Edit a view's strokes in place: move ends, add, remove, reverse.

    The logic behind the browser page's editing, usable on its own. It
    holds a draft: `lines`, each bound to a run or not bound yet. A
    line with no run is drawn but not in `view()`; bind it by naming its
    run (`assign()`), or bind every such line on lit hardware with
    `drawing()` and `free_runs` (the page's "Bind unbound lines").
    Nothing changes the config: `view()` is what saving writes.

    Every change moves `step` on; each action takes the `step` it was
    made on and refuses an out-of-date one with `EditChanged`. `undo()`
    and `redo()` step through every change.
    """

    def __init__(self, view: View, runs: list[Run], *, lines: list[Line] = ()):
        """Start editing a view.

        A stroke whose run isn't in `runs` (the boundaries were re-marked
        since) becomes a line with no run, listed in `dropped`, so its
        place in the drawing isn't lost.

        Args:
            view: The view to edit; it isn't changed.
            runs: Every run its strokes may bind, in run order.
            lines: Lines with no run to add after its strokes.
        """
        self.runs = list(runs)
        """Every run a line may bind, in run order."""
        known = {r.id for r in self.runs}
        self.lines: list[DraftLine] = []
        """The draft, in drawing order."""
        self.dropped: list[str] = []
        """Runs the view bound that `runs` doesn't have; their lines have no run."""
        for s in view.strokes:
            if s.run in known:
                self.lines.append(DraftLine(tuple(s.start), tuple(s.end), s.run))
            else:
                self.dropped.append(s.run)
                self.lines.append(DraftLine(tuple(s.start), tuple(s.end)))
        for a, b in lines:
            self.lines.append(DraftLine(tuple(a), tuple(b)))
        self.step = 0
        """How many changes the draft has had (undo and redo count too)."""
        self._undo: list[list[DraftLine]] = []
        self._redo: list[list[DraftLine]] = []

    # -- state --

    @property
    def free_runs(self) -> list[Run]:
        """The runs no line is bound to, in run order."""
        used = {line.run for line in self.lines}
        return [r for r in self.runs if r.id not in used]

    @property
    def unbound(self) -> list[int]:
        """Indices of the lines with no run."""
        return [i for i, line in enumerate(self.lines) if line.run is None]

    @property
    def can_undo(self) -> bool:
        """Whether there's a change to undo."""
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        """Whether there's an undone change to redo."""
        return bool(self._redo)

    def view(self) -> View:
        """Return the view the draft makes: its bound lines, in drawing order."""
        return View([Stroke(line.run, line.start, line.end) for line in self.lines if line.run is not None])

    def drawing(self) -> Drawing:
        """Return the lines with no run, in order, as a drawing to bind."""
        return Drawing([(line.start, line.end) for line in self.lines if line.run is None])

    def problems(self) -> list[str]:
        """Return what would leave the view incomplete, in words.

        Returns:
            One line each for lines with no run, runs no line binds (per
            controller, or all of a controller's at once) and runs the
            view bound that no longer exist; empty when every run is
            placed.
        """
        out = []
        if self.unbound:
            out.append(f"lines with no run, so not in the view: {self.unbound}")
        free = self.free_runs
        if free:
            parts = []
            for ctrl in dict.fromkeys(r.ctrl for r in self.runs):
                mine = [r.id for r in free if r.ctrl == ctrl]
                total = sum(r.ctrl == ctrl for r in self.runs)
                if mine and len(mine) == total:
                    parts.append(f"none of {ctrl}'s {total}")
                elif mine:
                    parts.extend(mine)
            out.append(f"runs not in the view: {', '.join(parts)}")
        if self.dropped:
            out.append(f"no longer runs (re-marked boundaries?), so their lines have no run: {self.dropped}")
        return out

    # -- actions --

    def add(self, start, end, run: Optional[str] = None, *, step: Optional[int] = None) -> int:
        """Add a line, bound to a run or not.

        Args:
            start: The run's first LED's end, `(x, y)`.
            end: The run's last LED's end, `(x, y)`.
            run: The run it binds; `None` for none yet.
            step: The `step` the edit was made on; `None` skips the check.

        Returns:
            The new line's index.

        Raises:
            EditChanged: If `step` is out of date.
            ValueError: If a point isn't two finite numbers, the ends are
                the same point, or the run is unknown or already bound.
        """
        self._check(step)
        line = DraftLine(_xy(start, "start"), _xy(end, "end"), self._free_run(run))
        _check_length(line)
        self._change()
        self.lines.append(line)
        return len(self.lines) - 1

    def move(self, index: int, start=None, end=None, *, step: Optional[int] = None) -> None:
        """Move one or both ends of a line.

        Args:
            index: The line's index.
            start: The first LED's end's new place; `None` leaves it.
            end: The last LED's end's new place; `None` leaves it.
            step: The `step` the edit was made on; `None` skips the check.

        Raises:
            EditChanged: If `step` is out of date.
            ValueError: If there's no such line, a point isn't two finite
                numbers, or the ends would be the same point.
        """
        self._check(step)
        old = self._line(index)
        line = DraftLine(
            old.start if start is None else _xy(start, "start"),
            old.end if end is None else _xy(end, "end"),
            old.run,
        )
        _check_length(line)
        self._change()
        self.lines[index] = line

    def assign(self, index: int, run: Optional[str], *, step: Optional[int] = None) -> None:
        """Bind a line to a run, or unbind it with `None`.

        Giving it the run it already binds changes nothing.

        Args:
            index: The line's index.
            run: A run no other line binds, or `None`.
            step: The `step` the edit was made on; `None` skips the check.

        Raises:
            EditChanged: If `step` is out of date.
            ValueError: If there's no such line, or the run is unknown
                or bound to another line.
        """
        self._check(step)
        old = self._line(index)
        run = None if run is None else self._free_run(run, old.run)
        if run == old.run:
            return
        self._change()
        self.lines[index] = DraftLine(old.start, old.end, run)

    def reverse(self, index: int, *, step: Optional[int] = None) -> None:
        """Swap a line's ends: its run starts from the other end.

        Args:
            index: The line's index.
            step: The `step` the edit was made on; `None` skips the check.

        Raises:
            EditChanged: If `step` is out of date.
            ValueError: If there's no such line.
        """
        self._check(step)
        old = self._line(index)
        self._change()
        self.lines[index] = DraftLine(old.end, old.start, old.run)

    def remove(self, index: int, *, step: Optional[int] = None) -> None:
        """Remove a line; its run, if any, leaves the view.

        Args:
            index: The line's index; later lines move down one.
            step: The `step` the edit was made on; `None` skips the check.

        Raises:
            EditChanged: If `step` is out of date.
            ValueError: If there's no such line.
        """
        self._check(step)
        self._line(index)
        self._change()
        del self.lines[index]

    def undo(self, *, step: Optional[int] = None) -> bool:
        """Undo the last change.

        Args:
            step: The `step` the edit was made on; `None` skips the check.

        Returns:
            Whether there was a change to undo.

        Raises:
            EditChanged: If `step` is out of date.
        """
        self._check(step)
        if not self._undo:
            return False
        self._redo.append(self.lines)
        self.lines = self._undo.pop()
        self.step += 1
        return True

    def redo(self, *, step: Optional[int] = None) -> bool:
        """Redo the last change undone.

        Args:
            step: The `step` the edit was made on; `None` skips the check.

        Returns:
            Whether there was a change to redo.

        Raises:
            EditChanged: If `step` is out of date.
        """
        self._check(step)
        if not self._redo:
            return False
        self._undo.append(self.lines)
        self.lines = self._redo.pop()
        self.step += 1
        return True

    # -- inside --

    def _check(self, step: Optional[int]) -> None:
        """Refuse an edit made on an out-of-date step."""
        if step is not None and step != self.step:
            raise EditChanged(
                f"the view changed (step {step} -> {self.step}) before this arrived; "
                "look at it again and redo the edit"
            )

    def _line(self, index) -> DraftLine:
        """Return a line by index.

        Raises:
            ValueError: If there's no such line.
        """
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(self.lines):
            raise ValueError(f"no line {index!r} (have {len(self.lines)})")
        return self.lines[index]

    def _free_run(self, run: Optional[str], mine: Optional[str] = None) -> Optional[str]:
        """Return a run a line may bind: known, and not another line's.

        Args:
            run: The run's id, or `None`.
            mine: The run the line binds now, which it may keep.

        Raises:
            ValueError: If the run is unknown or another line binds it.
        """
        if run is None or run == mine:
            return run
        if run not in {r.id for r in self.runs}:
            raise ValueError(f"{run!r} isn't a run (have: {[r.id for r in self.runs]})")
        for i, line in enumerate(self.lines):
            if line.run == run:
                raise ValueError(f"{run} is already line {i}'s; unbind or remove that line first")
        return run

    def _change(self) -> None:
        """Record the draft before a change, for undo."""
        self._undo.append(list(self.lines))
        self._redo.clear()
        self.step += 1


def _xy(p, key: str) -> tuple[float, float]:
    """Return a point as two finite floats.

    Raises:
        ValueError: If it isn't two finite numbers.
    """
    try:
        x, y = p
        ok = all(not isinstance(v, bool) and math.isfinite(v) for v in (x, y))
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise ValueError(f"{key} must be [x, y], two finite numbers; got {p!r}")
    return (float(x), float(y))


def _check_length(line: DraftLine) -> None:
    """Refuse a line whose ends are the same point.

    Raises:
        ValueError: If they are.
    """
    if line.start == line.end:
        raise ValueError("a line's two ends must be different points")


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
        return _ViewPlot(self, ax, labels=labels, size=size).ax


def _view_positions(view: View, runs: dict[str, Run]) -> np.ndarray:
    """Return where a view places every LED of its bound runs.

    Args:
        view: The view.
        runs: `{run_id: Run}`; strokes on other runs are left out.

    Returns:
        `(n, 2)` positions.
    """
    xy = [s.positions(runs[s.run].len) for s in view.strokes if s.run in runs]
    return np.concatenate(xy) if xy else np.zeros((0, 2))


def _plot_bounds(xy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return the corners a plot of LED positions shows, with room to spare.

    Args:
        xy: `(n, 2)` LED positions.

    Returns:
        `(lo, hi)`: the lower-left and upper-right corners.
    """
    xy = xy if len(xy) else np.zeros((1, 2))
    # Room for labels and ticks: a share of the longer side, so a flat view gets some too.
    pad = 0.06 * max(float(np.ptp(xy, axis=0).max()), 10.0)
    return xy.min(axis=0) - pad, xy.max(axis=0) + pad


def _figure_size(lo: np.ndarray, hi: np.ndarray, *, width: float) -> tuple[float, float]:
    """Return a figure size, in inches, with the shape of a plot's bounds.

    The figure fits in `width` by 16 inches, so a tall view gets a
    narrower figure rather than a squashed one. It is at least 3 inches
    tall, which leaves a very flat view room for its title.

    Args:
        lo: The bounds' lower-left corner, from `_plot_bounds()`.
        hi: The bounds' upper-right corner.
        width: The widest the figure may be.

    Returns:
        `(width, height)`.
    """
    aspect = (hi[1] - lo[1]) / (hi[0] - lo[0])
    max_height = 16.0
    if width * aspect > max_height:
        return max_height / aspect, max_height
    return width, max(width * aspect, 3.0)


class _ViewPlot:
    """A drawn capture whose colors and labels can be updated in place.

    `ViewCapture.plot()` draws once with it; `ViewStream` keeps one and
    calls `update_colors()` per frame and `update_overlay()` when the
    segments change, so the figure is never rebuilt.
    """

    def __init__(self, capture: ViewCapture, ax: Optional["Axes"] = None, *, labels: bool, size: float):
        """Draw a capture.

        Args:
            capture: The capture to draw.
            ax: The axes to draw on. Defaults to a new figure's.
            labels: Whether to draw segment names.
            size: The marker area of a sampled LED, in points squared.
        """
        import matplotlib.pyplot as plt

        self.labels = labels
        self.size = size
        leds = capture.leds()
        lo, hi = _plot_bounds(leds["xy"])
        if ax is None:
            _, ax = plt.subplots(figsize=_figure_size(lo, hi, width=12.0))
        self.ax = ax
        ax.set_facecolor("#111111")
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])
        self._dots: list = []
        self._sampled: Optional[np.ndarray] = None
        self._overlay: list = []
        self.update_colors(capture, leds)
        self.update_overlay(capture)
        ax.set_xlim(lo[0], hi[0])
        ax.set_ylim(lo[1], hi[1])

    def update_colors(self, capture: ViewCapture, leds: Optional[dict] = None) -> None:
        """Recolor the dots from a capture's frames.

        Redraws the dots only when which LEDs were sampled changed.

        Args:
            capture: The capture.
            leds: `capture.leds()`, if already computed.
        """
        leds = leds if leds is not None else capture.leds()
        colors = leds["rgb"] / 255.0
        masks = (~leds["sampled"], leds["sampled"])
        if self._sampled is not None and np.array_equal(self._sampled, leds["sampled"]):
            for dots, mask in zip(self._dots, masks):
                if dots is not None:
                    dots.set_facecolor(colors[mask])
            return
        for dots in self._dots:
            if dots is not None:
                dots.remove()
        self._dots = []
        for mask, s in zip(masks, (self.size * 0.35, self.size)):
            self._dots.append(
                self.ax.scatter(
                    leds["xy"][mask, 0],
                    leds["xy"][mask, 1],
                    s=s,
                    c=colors[mask],
                    edgecolors="#444444",
                    linewidths=0.3,
                )
                if mask.any()
                else None
            )
        self._sampled = leds["sampled"].copy()

    def update_overlay(self, capture: ViewCapture) -> None:
        """Redraw segment edges, names and the title from a capture.

        Args:
            capture: The capture.
        """
        from matplotlib.collections import LineCollection

        for artist in self._overlay:
            artist.remove()
        self._overlay = []
        ax = self.ax
        ticks = capture.segment_edges()
        if ticks:
            self._overlay.append(ax.add_collection(LineCollection(ticks, colors="#bbbbbb", linewidths=0.8), autolim=False))
        if self.labels:
            for _, name, (x, y), angle in capture.segment_labels():
                # Beside the stroke, not on it: offset along the upright text's "up".
                up = math.radians(angle + 90)
                self._overlay.append(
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
                )
        parts = []
        for ctrl, frame in capture.frames.items():
            layout = capture.layouts.get(ctrl) or "no known layout"
            sent = "every LED" if frame.stride == 1 else f"every {_ordinal(frame.stride)} LED"
            parts.append(f"{ctrl}: {layout}, {sent} sent")
        ax.set_title(f"{capture.name}\n" + "; ".join(parts), fontsize=9)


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
