"""Palette values, and the per-controller catalogs that resolve them.

A palette value names a palette, never its id: `inst.palettes.Lava`,
`inst.palettes["Red & Blue"]`, or a synced custom palette by the name
`Installation.push_palette()` gave it. `Installation.seg(pal=...)`,
`Installation.pal()` and `Device.set_pal()` take one, and each
controller resolves it to its own id when it's queued. Only
controllers the selector matched are checked, and one that lacks the
palette fails the call before anything is queued.

Built-in palettes (and the six state-defined ones, ids 0-5) have the
same id on every controller that has them, so their values are
generated into `palette_defs` from WLED's own sources. Custom palettes
are where resolving pays off: a synced custom palette sits at the same
slot (`/palette<n>.json`) on every controller, but that slot is id
`200 - n` on WLED 16.0+ and `255 - n` before, and a value resolves to
whichever id each controller uses.

`Installation.palettes` and `Device.palettes` are
`palette_defs.Palettes` catalogs: they offer the palettes the
controllers report, so `inst.palettes.<Tab>` lists what you can use. A
device's catalog also holds each palette's id and gradient stops, and
finds palettes that blend into each other (`nearest()`).

Names are turned into identifiers like effects' are, with `&` read as
`And` and an underscore between two numbers: `"Red & Blue"` is
`RedAndBlue`, `"* Colors 1&2"` is `Colors1And2` and `"C9 2"` is
`C9_2`. Custom palettes take their synced name, else `Custom<n>` for
slot `n`; usermod palettes are `Usermod<id>`.

Example:
    ```python
    inst.seg(where_tags="beam", fx=inst.fx.Rainbow(), pal=inst.palettes.Lava)
    inst.p0.palettes.id_of(inst.palettes.Lava)    # 8
    inst.p0.palettes[200]                         # <Palette Custom0 (custom)>
    ```
"""

from __future__ import annotations

import dataclasses
import difflib
import html
import keyword
import re
import warnings
from itertools import combinations
from typing import Callable, Iterator, Mapping, Optional, Union

from wled_conductor.colors import ColorUtils, PaletteColor
from wled_conductor.const import PaletteConstants as PC
from wled_conductor.models import _classify_mutable_palette_ids, _is_v16_plus, _parse_wled_version

STATE_DEFINED_COUNT = 6
"""Palette ids 0-5 draw from the segment's colors and have no gradient."""

_FALLBACK_KEY = re.compile(r"(Custom|Usermod)\d+")


def _palette_key(name: str) -> Optional[str]:
    """Return the identifier for a palette name, or `None`.

    Args:
        name: The name WLED reports, or a synced palette's name.

    Returns:
        A PascalCase identifier, or `None` if the name has no letters or
        digits.
    """
    text = name.replace("&", " And ").replace("+", " Plus ")
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", text) if p]
    if not parts:
        return None
    ident = parts[0][0].upper() + parts[0][1:]
    for prev, part in zip(parts, parts[1:]):
        # "C9 2" is C9_2: joined, two numbers would read as one.
        sep = "_" if prev[-1].isdigit() and part[0].isdigit() else ""
        ident += sep + part[0].upper() + part[1:]
    if ident[0].isdigit():
        ident = "Pal" + ident
    return ident + "_" if keyword.iskeyword(ident) else ident


@dataclasses.dataclass(frozen=True, eq=False)
class Palette:
    """A palette, by name; each controller resolves it to its own id.

    Get one from `Installation.palettes` or `Device.palettes`. Two
    values are equal when they name the same palette, whichever catalog
    made them.
    """

    name: str
    """WLED's name for it (`"Red & Blue"`), or a synced palette's name.

    Empty for an unnamed custom palette and a usermod palette.
    """
    key: str
    """The identifier, e.g. `"RedAndBlue"`, `"Custom0"`."""
    kind: str
    """`"state_defined"`, `"builtin"`, `"custom"` or `"usermod"`."""
    since: Optional[str] = None
    """The first release with it (a generated built-in only)."""

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Palette):
            return NotImplemented
        return (self.kind, self.key) == (other.kind, other.key)

    def __hash__(self) -> int:
        return hash((self.kind, self.key))

    def __repr__(self) -> str:
        return f"<Palette {self.key} ({self.kind})>"


class PaletteGradient:
    """One palette's gradient stops on one controller.

    Built-in, custom and usermod palettes have one; the state-defined ids
    0-5 don't. Get one from a device's catalog: `Device.palettes.gradients`
    or `Device.palettes.gradient()`.
    """

    def __init__(self, id: int, palette: Palette, data: Optional[list] = None):
        """Initialize from raw gradient stops.

        Args:
            id: The palette's id on this controller.
            palette: The palette's value.
            data: Raw gradient stops from `/json/palx`, `[[pos, r, g, b],
                ...]`.
        """
        self.id = id
        """The palette's id on this controller."""
        self.palette = palette
        """The palette's value."""
        self.stops: list[list] = data if data is not None else []
        """Raw gradient stops, `[[pos, r, g, b], ...]`."""
        self.n_colors = len(self.stops)
        """Number of gradient stops."""
        self.neighbors: list[dict] = []
        """Nearest palettes by blend distance; see `build_distance_data()`."""
        # Parsed once here: distance math reads these O(n^2) times.
        self._colors: list[PaletteColor] = [PaletteColor(*c) for c in self.stops]
        for i, c in enumerate(self._colors):
            setattr(self, f"c{i}", c)

    def __repr__(self) -> str:
        return f"<PaletteGradient(id={self.id}, name={self.name!r}, ptype={self.ptype!r})>"

    @property
    def name(self) -> str:
        """The palette's identifier (`Palette.key`)."""
        return self.palette.key

    @property
    def ptype(self) -> str:
        """`"builtin"`, `"custom"` or `"usermod"` (`Palette.kind`)."""
        return self.palette.kind

    @property
    def cstart(self) -> PaletteColor:
        """The first gradient stop."""
        return self._colors[0]

    @property
    def cend(self) -> PaletteColor:
        """The last gradient stop."""
        return self._colors[-1]

    @property
    def start_lab(self) -> tuple[float, float, float]:
        """The first gradient stop in CIELAB."""
        return self.cstart.to_lab()

    @property
    def end_lab(self) -> tuple[float, float, float]:
        """The last gradient stop in CIELAB."""
        return self.cend.to_lab()

    def lab_colors(self) -> list[tuple[float, float, float]]:
        """Return every gradient stop in CIELAB.

        Returns:
            A list of `(L, a, b)` tuples, in stop order.
        """
        return [c.to_lab() for c in self._colors]

    def mean_lab_lum(self) -> float:
        """Return the mean CIELAB lightness across the gradient stops."""
        return ColorUtils.mean_lab_lum(self._colors)

    def _label(self) -> str:
        """Return the id and name a preview labels this gradient with."""
        return f"{self.id} {self.palette.name or self.palette.key}"

    def _css(self) -> str:
        """Return the stops as a CSS `linear-gradient()`."""
        stops = [f"rgb({c.red},{c.green},{c.blue}) {c.position / 255:.1%}" for c in self._colors]
        if len(stops) == 1:
            stops *= 2
        return f"linear-gradient(to right, {', '.join(stops) or 'transparent, transparent'})"

    def _rgb_at(self, pos: float) -> tuple[int, int, int]:
        """Return the color at a 0-255 position, blending the nearest stops."""
        cs = self._colors
        if not cs:
            return (0, 0, 0)
        hi = next((i for i, c in enumerate(cs) if c.position >= pos), len(cs) - 1)
        lo = max(hi - 1, 0)
        a, b = cs[lo], cs[hi]
        t = 0.0 if b.position == a.position else min(max((pos - a.position) / (b.position - a.position), 0.0), 1.0)
        return tuple(round(x + (y - x) * t) for x, y in zip((a.red, a.green, a.blue), (b.red, b.green, b.blue)))

    def _ansi(self, width: int = 48) -> str:
        """Return the gradient as one line of true-color ANSI cells."""
        cells = []
        for x in range(width):
            r, g, b = self._rgb_at(x * 255 / (width - 1))
            cells.append(f"\033[48;2;{r};{g};{b}m ")
        return "".join(cells) + "\033[0m"

    def show(self):
        """Display this gradient as a color strip.

        Use it to see what a palette looks like before you set it. In a
        Jupyter/IPython context (detected by whether `IPython.display`
        imports), returns an `IPython.display.HTML` strip -- rendered
        automatically if this call is a cell's last expression,
        otherwise pass the result to `IPython.display.display()`.
        Without IPython installed, prints a true-color ANSI strip to the
        terminal instead; either way, there's no hard dependency.

        The strip blends linearly between the stops, so it's close to,
        not exactly, what the LEDs show: WLED resamples a palette to 16
        colors before drawing it.

        Returns:
            An `IPython.display.HTML` object, or `None` when it printed
            to the terminal instead.

        See Also:
            - [`PaletteCatalog.show()`][wled_conductor.palettes.PaletteCatalog.show]:
              several palettes at once.
        """
        try:
            from IPython.display import HTML
        except ImportError:
            HTML = None
        if HTML is not None:
            return HTML(_strip_html([self]))
        print(f"{self._ansi()} {self._label()}")
        return None

    def distance(self, other: "PaletteGradient") -> dict[str, dict]:
        """Compute how well this palette blends into another, 4 ways.

        Two adjacent segments can each be reversed with `rev`, so there are
        4 ways to join the gradients. Each is scored by the CIE76 delta-E
        between the colors that meet at the join.

        The 4 distances are the same whichever palette calls this, but the
        orientation labels are not: they assume `self` is on the first
        (upstream) segment and `other` on the second. To place `other`
        first, use `other.distance(self)`'s labels.

        Args:
            other: The palette on the second (downstream) segment.

        Returns:
            A dict keyed by orientation: `"default"` (both as-is),
            `"rev_b"` (other reversed), `"rev_a"` (self reversed) and
            `"rev_ab"` (both reversed). Each value holds `d` (the
            delta-E), `merge_point`, `name` (other's name), `description`
            (e.g. `"a->rev(b)"`) and `command` (a ready-to-paste
            `.seg(...).seg(...).sync()` chain).
        """
        a_start, a_end = self.start_lab, self.end_lab
        b_start, b_end = other.start_lab, other.end_lab
        d = {
            "default": ColorUtils.euclidian_distance(a_end, b_start),
            "rev_b": ColorUtils.euclidian_distance(a_end, b_end),
            "rev_a": ColorUtils.euclidian_distance(a_start, b_start),
            "rev_ab": ColorUtils.euclidian_distance(a_start, b_end),
        }
        return {o: _join(self.name, other.name, o, d[o]) for o in _ORIENTATIONS}


# orientation -> (merge point, a reversed, b reversed)
_ORIENTATIONS = {
    "default": ("a_end->b_start", False, False),
    "rev_b": ("a_end->b_end", False, True),
    "rev_a": ("a_start->b_start", True, False),
    "rev_ab": ("a_start->b_end", True, True),
}
_ORIENTATION_BY_MERGE = {merge: o for o, (merge, _, _) in _ORIENTATIONS.items()}


def _strip_html(gradients: list[PaletteGradient]) -> str:
    """Return labeled HTML color strips, one row per gradient."""
    rows = "".join(
        '<div style="display:flex;align-items:center;gap:10px;margin:3px 0;">'
        f'<div style="width:320px;height:22px;flex:none;background:{g._css()};'
        'border-radius:4px;border:1px solid rgba(0,0,0,.25);"></div>'
        f'<span style="font:13px monospace;">{html.escape(g._label())}</span></div>'
        for g in gradients
    )
    return f"<div>{rows}</div>"


def _join(a_name: str, b_name: str, orientation: str, d: float) -> dict:
    """Return one `PaletteGradient.distance()` entry, labelled for its palettes."""
    merge_point, rev_a, rev_b = _ORIENTATIONS[orientation]
    a = f"rev({a_name})" if rev_a else a_name
    b = f"rev({b_name})" if rev_b else b_name
    return {
        "d": d,
        "merge_point": merge_point,
        "name": b_name,
        "description": f"{a}->{b}",
        "command": (
            f".seg(seg_tags=[], seg_kwd='', pal=inst.palettes.{a_name}, rev={rev_a})"
            f".seg(seg_tags=[], seg_kwd='', pal=inst.palettes.{b_name}, rev={rev_b}).sync()"
        ),
    }


PaletteLike = Union[Palette, str]


class PaletteCatalog:
    """The palettes one controller, or a whole installation, offers.

    Get one from `Device.palettes` or `Installation.palettes` (both are
    the `palette_defs.Palettes` subclass, which declares every built-in
    for editors). Look palettes up by attribute (`palettes.Lava`), by
    name or identifier (`palettes["Red & Blue"]`) or, on a device's
    catalog, by id (`palettes[8]`). Iterating yields the values.

    A device's catalog also holds each palette's gradient stops
    (`gradients`) and the blend-neighbor search (`build_distance_data()`,
    `nearest()`).
    """

    def __init__(
        self,
        palettes: Mapping[int, Palette] | list[Palette],
        label: str,
        *,
        gradients: Optional[Mapping[int, PaletteGradient]] = None,
        synced: frozenset[int] = frozenset(),
        version: Optional[str] = None,
    ):
        """Initialize from palette values.

        Prefer `Device.palettes` and `Installation.palettes`, which build
        catalogs for you.

        Args:
            palettes: For one controller, `{id: value}`; for an
                installation, a list of values.
            label: The controller or installation name, for messages.
            gradients: `{id: PaletteGradient}` for one controller.
                Defaults to none.
            synced: Ids of this controller's synced custom palettes.
                Defaults to none.
            version: The controller's firmware version, for messages.
        """
        self._source: Optional[Callable[[], Mapping[str, "PaletteCatalog"]]] = None
        self._index(palettes, label, gradients, synced, version)

    def _index(self, palettes, label, gradients, synced, version) -> None:
        """Store the values and build the lookup tables."""
        self.label = label
        """The controller's name (or IP), or `"installation"`."""
        self.version = version
        """The controller's firmware version, or `None` (installation)."""
        self._device = isinstance(palettes, Mapping)
        self._by_id: dict[int, Palette] = dict(palettes) if self._device else {}
        values = list(self._by_id.values()) if self._device else list(palettes)
        self._values: list[Palette] = []
        self._by_key: dict[str, Palette] = {}
        self._id_by_key: dict[str, int] = {}
        self._by_name: dict[str, Palette] = {}
        ids = list(self._by_id) if self._device else [None] * len(values)
        for pid, value in zip(ids, values):
            if value.key in self._by_key:
                warnings.warn(
                    f"{label}: palettes {self._id_by_key.get(value.key)} and {pid} are both "
                    f"named {value.key!r}; keeping the first. Reach the other by id.",
                    RuntimeWarning,
                )
                continue
            self._values.append(value)
            self._by_key[value.key] = value
            if value.name:
                self._by_name.setdefault(value.name, value)
            if pid is not None:
                self._id_by_key[value.key] = pid
        self.gradients: dict[int, PaletteGradient] = dict(gradients or {})
        """`{id: PaletteGradient}` for each palette with gradient stops.

        One controller's only; empty on an installation's catalog.
        """
        self.synced = frozenset(synced)
        """Ids of this controller's synced custom palettes."""
        self.distance_data: dict[str, list[dict]] = {}
        """`{palette_key: [neighbors]}`; see `build_distance_data()`."""
        self.distance_data_by_id: dict[int, list[dict]] = {}
        """Untrimmed, unsorted `{palette_id: [neighbor entries]}`.

        Set by `build_distance_data()`; the source for the
        `PaletteIndexStore` built-in cache.
        """
        self._signature = None

    @classmethod
    def from_device(
        cls,
        names: list[str],
        data: Mapping[int, list],
        info: Optional[dict] = None,
        *,
        synced_names: Optional[Mapping[int, str]] = None,
        label: str = "?",
    ) -> "PaletteCatalog":
        """Build one controller's catalog from its palette names and data.

        Built-ins `palette_defs` knows use its values; others (firmware
        newer than the generated values) get one from the controller's
        name for them.

        Args:
            names: WLED's built-in palette name list (`/json`'s
                `palettes`), state-defined ids included. Custom and
                usermod ids fall outside it.
            data: `{palette_id: raw_gradient_stops}` from `/json/palx`.
            info: The controller's raw `/json` `info` object. Makes custom
                vs usermod classification version-aware; when omitted,
                types are guessed from id ranges.
            synced_names: `{slot: name}` for this controller's synced
                custom palettes (`SyncedPaletteStore.names_for()`).
                Defaults to none.
            label: The controller's name (or IP), for messages.

        Returns:
            The catalog.

        Warns:
            RuntimeWarning: If a palette id isn't predicted by
                `info.cpalcount`/`umpalcount`, or two palettes resolve to
                the same identifier (the first keeps it).
        """
        from wled_conductor.palette_defs import BUILTIN_PALETTES

        known = {p.name: p for p in BUILTIN_PALETTES}
        version = _parse_wled_version((info or {}).get("ver"))
        base = PC.WLED_CUSTOM_PALETTE_ID_BASE if _is_v16_plus(version) else PC.WLED_CUSTOM_PALETTE_ID_BASE_LEGACY
        id_ptypes: dict[int, str] = {}
        if info is not None:
            id_ptypes = _classify_mutable_palette_ids(info.get("cpalcount"), info.get("umpalcount"), version)
        synced_names = synced_names or {}

        values: dict[int, Palette] = {}
        for pid, name in enumerate(names):
            kind = "state_defined" if pid < STATE_DEFINED_COUNT else "builtin"
            value = known.get(name)
            if value is None or value.kind != kind:
                value = Palette(name, _palette_key(name) or f"Builtin{pid}", kind)
            values[pid] = value
        synced = set()
        for pid in sorted(data):
            if pid < len(names):
                continue
            if info is not None and pid not in id_ptypes:
                warnings.warn(
                    f"{label}: palette id {pid} wasn't predicted by "
                    f"info.cpalcount/umpalcount for firmware version "
                    f"{(info or {}).get('ver')!r} -- falling back to a "
                    f"guess from its id range.",
                    RuntimeWarning,
                )
            kind = id_ptypes.get(pid) or ("usermod" if pid > base else "custom")
            if kind == "usermod":
                values[pid] = Palette("", f"Usermod{pid}", "usermod")
                continue
            slot = base - pid
            name = synced_names.get(slot)
            if name is not None:
                synced.add(pid)
            key = (_palette_key(name) if name else None) or f"Custom{slot}"
            values[pid] = Palette(name or "", key, "custom")
        # Custom ids count down: list them in slot order, after the built-ins.
        ordered = {pid: values[pid] for pid in range(len(names))}
        for kind in ("custom", "usermod"):
            ordered.update(
                (pid, v) for pid, v in sorted(values.items(), key=lambda kv: -kv[0]) if v.kind == kind
            )
        gradients = {
            pid: PaletteGradient(pid, ordered[pid], raw)
            for pid, raw in data.items()
            if pid >= STATE_DEFINED_COUNT and pid in ordered
        }
        return cls(
            ordered, label, gradients=gradients, synced=frozenset(synced),
            version=(info or {}).get("ver"),
        )

    @classmethod
    def merged(cls, source: Callable[[], Mapping[str, "PaletteCatalog"]]) -> "PaletteCatalog":
        """Return an installation-wide catalog over controllers' catalogs.

        Offers every palette at least one controller has. Rebuilds itself
        whenever a controller's catalog is replaced (its palettes were
        re-read), so it never goes stale.

        Args:
            source: Returns `{ctrl_name: catalog}`, called on each use.

        Returns:
            The installation-wide catalog, with no ids.
        """
        catalog = cls.__new__(cls)
        catalog._source = source
        catalog._signature = None
        return catalog

    def _ensure(self) -> None:
        """Rebuild an installation's catalog if a controller's changed."""
        source = self.__dict__.get("_source")
        if source is None:
            return
        catalogs = {k: v for k, v in source().items() if v is not None}
        signature = tuple((k, id(v)) for k, v in catalogs.items())
        if signature == self._signature:
            return
        values: list[Palette] = []
        seen: set[Palette] = set()
        for catalog in catalogs.values():
            for value in catalog._values:
                if value not in seen:
                    seen.add(value)
                    values.append(value)
        order = {"state_defined": 0, "builtin": 1, "custom": 2, "usermod": 3}
        values.sort(key=lambda v: order[v.kind])
        self._index(values, "installation", None, frozenset(), None)
        self._source = source
        self._signature = signature

    def __getattr__(self, name: str) -> Palette:
        if name.startswith("_"):
            raise AttributeError(name)
        self._ensure()
        if name in self.__dict__:
            return self.__dict__[name]
        try:
            return self._by_key[name]
        except KeyError:
            raise AttributeError(self._missing(name)) from None

    def _missing(self, name: str) -> str:
        """Explain why a palette isn't here."""
        from wled_conductor.palette_defs import BUILTIN_PALETTES

        where = self.label + (f" (WLED {self.version})" if self.version else "")
        known = next((p for p in BUILTIN_PALETTES if name in (p.key, p.name)), None)
        if known is not None:
            if not self._device:
                return f"no controller reports {known.key} (WLED {known.since}+)"
            return f"{where} doesn't report {known.key} (WLED {known.since}+)"
        close = difflib.get_close_matches(name, self._by_key, n=3)
        hint = f"; did you mean {', '.join(close)}?" if close else ""
        return f"{where} has no palette {name!r}{hint}"

    def __getitem__(self, key: Union[str, int]) -> Palette:
        """Return a palette by name, identifier or id.

        Args:
            key: A name (`"Red & Blue"`, or a synced palette's name), an
                identifier (`"RedAndBlue"`), or an id (a device's catalog
                only).

        Returns:
            The palette's value.

        Raises:
            KeyError: If no palette matches.
            TypeError: If an id is used on an installation-wide catalog.
        """
        self._ensure()
        if isinstance(key, int) and not isinstance(key, bool):
            if not self._device:
                raise TypeError(
                    "custom palette ids differ between controllers; look palettes up "
                    "by name on an installation, or by id on a device's catalog"
                )
            if key in self._by_id:
                return self._by_id[key]
            raise KeyError(f"{self.label} has no palette id {key}")
        if key in self._by_name:
            return self._by_name[key]
        if key in self._by_key:
            return self._by_key[key]
        raise KeyError(self._missing(key))

    def __contains__(self, key: object) -> bool:
        if isinstance(key, Palette):
            self._ensure()
            return self._by_key.get(key.key) == key
        try:
            self[key]  # type: ignore[index]
        except (KeyError, TypeError):
            return False
        return True

    def __iter__(self) -> Iterator[Palette]:
        self._ensure()
        return iter(self._values)

    def __len__(self) -> int:
        self._ensure()
        return len(self._values)

    def __dir__(self) -> list[str]:
        self._ensure()
        return sorted(set(super().__dir__()) | set(self._by_key))

    def __repr__(self) -> str:
        self._ensure()
        return f"<PaletteCatalog {self.label}: {len(self)} palettes>"

    def _resolve(self, palette: PaletteLike) -> Palette:
        """Return the value a palette or a name/identifier refers to."""
        if isinstance(palette, Palette):
            return palette
        return self[palette]

    def id_of(self, palette: PaletteLike) -> int:
        """Return this controller's id for a palette.

        Args:
            palette: A value from any catalog, or a name or identifier.

        Returns:
            The id WLED uses for it on this controller.

        Raises:
            ValueError: If this controller doesn't have the palette.
            TypeError: On an installation-wide catalog.
        """
        self._ensure()
        if not self._device:
            raise TypeError(
                "an installation-wide palette resolves per controller; "
                "use a device's catalog (inst.p0.palettes.id_of(...))"
            )
        try:
            value = self._resolve(palette)
        except KeyError as e:
            raise ValueError(e.args[0]) from None
        pid = self._id_by_key.get(value.key)
        if pid is None or self._by_id[pid] != value:
            raise ValueError(self._missing(value.key))
        return pid

    def gradient(self, palette: Union[PaletteLike, int]) -> PaletteGradient:
        """Return a palette's gradient stops on this controller.

        Args:
            palette: A value, a name or identifier, or an id.

        Returns:
            The gradient.

        Raises:
            ValueError: If this controller doesn't have the palette, or it
                has no gradient (ids 0-5).
            TypeError: On an installation-wide catalog.
        """
        pid = palette if isinstance(palette, int) and not isinstance(palette, bool) else self.id_of(palette)
        if pid not in self.gradients:
            raise ValueError(f"{self.label}: palette {pid} has no gradient stops")
        return self.gradients[pid]

    def show(self, *palettes: Union[PaletteLike, int]):
        """Display palettes as labeled color strips, one per row.

        Use it to browse what a controller offers, or to compare a few
        palettes side by side; for one palette's gradient you already
        have, `PaletteGradient.show()` does the same. Renders like
        `PaletteGradient.show()`: HTML in a Jupyter/IPython context, else
        true-color ANSI strips printed to the terminal.

        Args:
            *palettes: Values, names or identifiers, or ids to show, in
                that order. Defaults to every palette with a gradient,
                in id order.

        Returns:
            An `IPython.display.HTML` object, or `None` when it printed
            to the terminal instead.

        Raises:
            ValueError: If this controller doesn't have a palette, or it
                has no gradient (ids 0-5).
            TypeError: On an installation-wide catalog.

        Example:
            ```python
            inst.p0.palettes.show()                                    # all of them
            inst.p0.palettes.show(inst.palettes.Lava, "Red & Blue")    # just these
            ```
        """
        self._ensure()
        if not self._device:
            raise TypeError(
                "an installation-wide palette resolves per controller; "
                "use a device's catalog (inst.p0.palettes.show(...))"
            )
        if palettes:
            gradients = [self.gradient(p) for p in palettes]
        else:
            gradients = [self.gradients[pid] for pid in sorted(self.gradients)]
        try:
            from IPython.display import HTML
        except ImportError:
            HTML = None
        if HTML is not None:
            return HTML(_strip_html(gradients))
        for g in gradients:
            print(f"{g._ansi()} {g._label()}")
        return None

    def _identity(self, pid: int) -> Optional[str]:
        """Return a synced custom palette's cross-controller identity.

        `None` for any other id: only a synced palette is known to hold
        the same gradient on every controller that records it.
        """
        if pid not in self.synced:
            return None
        return self._by_id[pid].key

    def build_distance_data(
        self,
        top_n: int = 10,
        update_neighbors: bool = True,
        cached_bb: Optional[dict[int, list[dict]]] = None,
    ) -> None:
        """Find each palette's nearest blend neighbors.

        For every ordered pair of gradient palettes, keeps the best of
        `PaletteGradient.distance()`'s 4 orientations, then each
        palette's `top_n` nearest neighbors. Results are stored, not
        returned: in `distance_data` (what `nearest()` reads),
        `distance_data_by_id`, and optionally each gradient's
        `.neighbors`.

        This answers "palette X is on the first segment; what blends
        into it on the next one?" for every palette. Orientation labels
        aren't symmetric, so `.distance()` runs in both directions of
        every pair (`n*(n-1)` calls) rather than copying results across.

        Args:
            top_n: How many nearest neighbors to keep per palette.
            update_neighbors: Whether to also set each gradient's
                `.neighbors`.
            cached_bb: Previously computed, full (untrimmed) neighbor lists
                keyed by palette id, normally the built-ins. Pairs where
                both ids are keys are reused instead of recomputed, so only
                pairs touching a mutable (custom/usermod) palette are
                computed. `Device.build_distance_data()` supplies this from
                a `PaletteIndexStore`. `None` computes every pair.
        """
        ids = list(self.gradients)
        neighbors: dict[int, list[dict]] = {pid: [] for pid in ids}
        cached_ids = set(cached_bb) if cached_bb else set()
        if cached_bb:
            # Labels are derived here, not trusted from the cache: only the
            # ids, distance and orientation are the cached data.
            for pid, entries in cached_bb.items():
                if pid in neighbors:
                    neighbors[pid] = [
                        {"id": e["id"], **_join(self.gradients[pid].name, self.gradients[e["id"]].name,
                                               _ORIENTATION_BY_MERGE[e["merge_point"]], e["d"])}
                        for e in entries
                        if e["id"] in self.gradients
                    ]
        for a_id, b_id in combinations(ids, 2):
            if a_id in cached_ids and b_id in cached_ids:
                continue
            a, b = self.gradients[a_id], self.gradients[b_id]
            best_ab = min(a.distance(b).values(), key=lambda o: o["d"])
            best_ba = min(b.distance(a).values(), key=lambda o: o["d"])
            neighbors[a_id].append({"id": b_id, "name": b.name, **best_ab})
            neighbors[b_id].append({"id": a_id, "name": a.name, **best_ba})

        # Kept untrimmed so a cache built at one top_n stays valid for another.
        self.distance_data_by_id = neighbors
        self.distance_data = {
            self.gradients[pid].name: sorted(entries, key=lambda e: e["d"])[:top_n]
            for pid, entries in neighbors.items()
        }
        if update_neighbors:
            for pid, gradient in self.gradients.items():
                gradient.neighbors = self.distance_data[gradient.name]

    def nearest(self, palette: PaletteLike, n: Optional[int] = None) -> list[dict]:
        """Return the palettes that blend best after one.

        Reads the last `build_distance_data()` result, which connecting
        builds.

        Args:
            palette: A value, or a name or identifier.
            n: How many to return. Defaults to however many
                `build_distance_data(top_n=...)` kept.

        Returns:
            Neighbor entries, nearest first, or `[]` if the palette is
            unknown or has no gradient.
        """
        try:
            key = self._resolve(palette).key
        except KeyError:
            return []
        entries = self.distance_data.get(key, [])
        return entries[:n] if n is not None else entries

    def display_nearest_commands(self, palette: PaletteLike, n: Optional[int] = None) -> None:
        """Render the nearest palettes' blend commands as notebook Markdown.

        Requires IPython.

        Args:
            palette: A value, or a name or identifier.
            n: How many neighbors to show. Defaults to all kept.
        """
        from IPython.display import Markdown, display

        commands = []
        for entry in self.nearest(palette, n=n):
            chain = entry["command"].replace(").", ")\\\n.")
            commands.append(f"### {entry['description']} distance {entry['d']:.4f}")
            commands.append("```python  ")
            commands.append(chain)
            commands.append("```  \n")
        display(Markdown("\n".join(commands)))
