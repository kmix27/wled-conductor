"""Effect values, and the per-controller catalogs that resolve them.

Every WLED effect is a class (generated into `effect_defs` from WLED's
own sources) with one keyword argument per control the effect shows in
WLED's UI. Calling the class makes a value: the effect plus the
parameters you set, which `Installation.seg(fx=...)`,
`Installation.eff()` and `Device.set_effect()` queue on any segment
selection.

A value names the effect and its parameters, never ids or slots. Each
controller resolves it against its own effect list when it's queued:
the effect id, which slot each parameter is on, and whether that
firmware has the effect and the parameter at all. Only controllers the
selector matched are checked, and a mismatch fails the call before
anything is queued.

`Installation.fx` and `Device.fx` are `effect_defs.Effects` catalogs:
they offer the effects the controllers report, so `inst.fx.<Tab>` lists
what you can use, and editors know each class's signature. An effect a
controller reports that `effect_defs` doesn't know (a usermod, or
firmware newer than the generated classes) gets a class built from the
controller's metadata at runtime, reachable the same way but unknown to
editors.

Names are turned into identifiers like this:

- **Effects:** PascalCase from the WLED name, so `"Fireworks 1D"` is
  `Fireworks1D`, `"Sparkle+"` is `SparklePlus` and `"TV Simulator"` is
  `TVSimulator`. Names WLED reports more than once (its `RSVD`
  placeholders) are left out.
- **Parameters:** snake_case from the control's label. Default labels
  map to `speed`, `intensity`, `custom1`-`custom3` and
  `option1`-`option3`; custom labels are converted, with `#` read as
  `num` and `%` as `pct` (`"# of dots"` is `num_dots`, `"Duty cycle"`
  is `duty_cycle`).

Example:
    ```python
    rb = inst.fx.Rainbow(speed=40, size=200)
    rb                                       # Rainbow(speed=40, size=200)
    inst.seg(where_tags="beam", fx=rb, pal=11)
    inst.p0.fx.seg_fields(rb)                # {'fx': 9, 'sx': 40, 'ix': 200}
    ```
"""

from __future__ import annotations

import dataclasses
import difflib
import keyword
import re
from typing import Any, Callable, ClassVar, Iterator, Mapping, Optional, Self, Union

from wled_conductor.parse_effect_metadata import _PARAM_DEFAULT_LABELS, _PARAM_FIELDS

_CANONICAL_PARAM_NAMES = dict(
    zip(
        _PARAM_FIELDS,
        ["speed", "intensity", "custom1", "custom2", "custom3", "option1", "option2", "option3"],
    )
)
_DEFAULT_LABEL_BY_SLOT = dict(zip(_PARAM_FIELDS, _PARAM_DEFAULT_LABELS))
_CHECKBOX_SLOTS = {"o1", "o2", "o3"}
# What WLED loads for a slot the effect's fxdata defaults don't list
# (DEFAULT_SPEED/INTENSITY/C1/C2/C3 in FX.h; checkboxes reset to false).
_FIRMWARE_DEFAULTS = {
    "sx": 128, "ix": 128, "c1": 128, "c2": 128, "c3": 16,
    "o1": False, "o2": False, "o3": False,
}
# An undeclared effect (empty fxdata) gets WLED's UI fallback controls.
_UNDECLARED_SLOTS = ("sx", "ix")


@dataclasses.dataclass(frozen=True)
class EffectParam:
    """One control an effect uses: a slider or a checkbox."""

    name: str
    """The keyword argument, e.g. `"duty_cycle"`."""
    slot: str
    """The `Segment` field it sets: `sx`, `ix`, `c1`-`c3` or `o1`-`o3`."""
    label: str
    """The control's label in WLED's UI, e.g. `"Duty cycle"`."""
    default: Union[int, bool]
    """The value WLED loads for it when it applies the effect's defaults.

    From the effect's fxdata defaults when listed there, else WLED's
    firmware default (128, 16 for `c3`, `False` for a checkbox). On a
    generated class, the newest release's; on a controller, its own.
    """
    since: Optional[str] = None
    """The first release with this control, if not every release has it."""
    until: Optional[str] = None
    """The last release with this control, if newer releases dropped it."""
    formerly: tuple[str, ...] = ()
    """Names the same control had on older releases (resolved for you)."""

    @property
    def kind(self) -> str:
        """`"checkbox"` for `o1`-`o3`, else `"slider"`."""
        return "checkbox" if self.slot in _CHECKBOX_SLOTS else "slider"

    @property
    def max(self) -> Optional[int]:
        """The slider's maximum (255, 31 for `c3`); `None` for a checkbox."""
        if self.kind == "checkbox":
            return None
        return 31 if self.slot == "c3" else 255

    def check(self, value: Any, effect: str) -> None:
        """Raise if `value` isn't valid for this control.

        Args:
            value: The value to check.
            effect: The effect's name, for the error message.

        Raises:
            TypeError: If a checkbox gets a non-bool, or a slider a
                non-int.
            ValueError: If a slider value is outside 0 to `max`.
        """
        if self.kind == "checkbox":
            if not isinstance(value, bool):
                raise TypeError(f"{effect}.{self.name} is a checkbox: pass True or False, not {value!r}")
            return
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{effect}.{self.name} is a 0-{self.max} slider: pass an int, not {value!r}")
        if not 0 <= value <= self.max:
            raise ValueError(f"{effect}.{self.name} must be 0-{self.max}, not {value}")


def _params(*params: EffectParam) -> dict[str, EffectParam]:
    """Return `{param.name: param}`, keeping the order given."""
    return {p.name: p for p in params}


class Effect:
    """The base class of every effect class.

    An instance is a value: an effect and the parameters set on it.
    Parameters left as `None` aren't sent, so the segment keeps its
    current value. Two values are equal when they name the same effect
    with the same parameters, whichever catalog made them.
    """

    wled_name: ClassVar[str] = ""
    """The effect's name as WLED reports it, e.g. `"Fireworks 1D"`."""
    key: ClassVar[str] = ""
    """The effect's identifier (its class name), e.g. `"Fireworks1D"`."""
    since: ClassVar[Optional[str]] = None
    """The first release with the effect (`None` on a runtime class)."""
    until: ClassVar[Optional[str]] = None
    """The last release with the effect, if newer releases dropped it."""
    params: ClassVar[Mapping[str, EffectParam]] = {}
    """`{name: EffectParam}` per control the effect uses, in slot order.

    On a generated class, every control any release has; a controller
    only accepts the ones its firmware has.
    """
    declared: ClassVar[bool] = True
    """Whether the effect declares its controls in fxdata.

    An undeclared effect (e.g. Solid) gets WLED's UI fallback: speed and
    intensity, every color slot and the palette.
    """
    uses_palette: ClassVar[bool] = True
    """Whether the effect shows a palette control."""
    colors: ClassVar[Mapping[int, str]] = {}
    """`{color_slot: label}` for each color slot the effect uses."""
    flags: ClassVar[frozenset[str]] = frozenset({"1"})
    """The effect's fxdata flag codes.

    `"0"` works on a single LED, `"1"` is optimized for 1D strips, `"2"`
    needs a 2D matrix, `"v"` is audio-reactive to volume and `"f"` to
    frequency. An effect that declares no flags has `"1"`, as WLED's UI
    reads it.
    """
    wled_defaults: ClassVar[Mapping[str, int]] = {}
    """The effect's fxdata defaults section, e.g. `{"sx": 24, "pal": 50}`.

    Includes keys outside the effect's parameters (`pal`, `mi`, `m12`,
    ...), which `defaults()` doesn't set.
    """

    def __init__(self, **params: Union[int, bool]) -> None:
        """Set the effect's parameters by keyword; each effect has its own.

        Every effect class replaces this with its own keyword-only
        signature.

        Args:
            **params: Parameter values by name (`speed=40`). Sliders
                take ints, checkboxes bools; omitted parameters stay
                unchanged on the segment.

        Raises:
            TypeError: Always, on `Effect` itself: get an effect class
                from `Installation.fx` or `Device.fx`.
        """
        raise TypeError("Effect is the base class; use an effect from inst.fx or a device's fx")

    def __post_init__(self) -> None:
        """Check each set parameter against its control."""
        object.__setattr__(self, "_use_defaults", False)
        object.__setattr__(self, "_with_palette", False)
        for name, value in self.values.items():
            self.params[name].check(value, self.key)

    @property
    def values(self) -> dict[str, Union[int, bool]]:
        """`{name: value}` for the parameters that are set, in slot order."""
        return {
            name: getattr(self, name)
            for name in self.params
            if getattr(self, name) is not None
        }

    @property
    def uses_defaults(self) -> bool:
        """Whether unset parameters take each controller's defaults.

        True for a value made by `defaults()`.
        """
        return self._use_defaults

    @property
    def with_palette(self) -> bool:
        """Whether each controller also loads the effect's default palette.

        True for a value made by `defaults(with_palette=True)`.
        """
        return self._with_palette

    @classmethod
    def defaults(cls, *, with_palette: bool = False, **overrides: Union[int, bool]) -> Self:
        """Return this effect with unset parameters at WLED's defaults.

        Each controller fills in the parameters you don't set with the
        values its own firmware loads when you pick the effect in WLED's
        UI, so the look doesn't depend on what the segment ran before.
        That covers all eight effect slots, including ones the effect
        doesn't declare but still reads (Fireworks 1D's third
        checkbox). The segment options in `wled_defaults` (`m12`, `si`,
        `rev`, `mi`, ...) aren't included.

        The palette changes only with `with_palette=True`, and only for an
        effect whose fxdata names one (Aurora's 50), as WLED's UI does.
        That palette then stays when you switch to an effect without one,
        like any palette you set. Palette 0 isn't the effect's palette:
        most effects draw their segment colors on it.

        Args:
            with_palette: Also set each controller's palette to the
                effect's default palette, where it has one.
            **overrides: Parameters to set instead of their default.

        Returns:
            A value that sets every parameter on each controller.

        Example:
            ```python
            inst.seg(fx=inst.fx.Aurora.defaults(with_palette=True))
            ```

        See Also:
            - [Palettes and effects](../concepts/palettes-presets.md#palettes-and-effects)
        """
        value = cls(**overrides)
        object.__setattr__(value, "_use_defaults", True)
        object.__setattr__(value, "_with_palette", with_palette)
        return value

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Effect):
            return NotImplemented
        return (self.key, self.values, self.uses_defaults, self.with_palette) == (
            other.key, other.values, other.uses_defaults, other.with_palette
        )

    def __hash__(self) -> int:
        return hash((self.key, tuple(self.values.items()), self.uses_defaults, self.with_palette))

    def __repr__(self) -> str:
        args = [f"{k}={v!r}" for k, v in self.values.items()]
        if self.with_palette:
            args.insert(0, "with_palette=True")
        joined = ", ".join(args)
        return f"{self.key}.defaults({joined})" if self.uses_defaults else f"{self.key}({joined})"


def _class_name(wled_name: str) -> Optional[str]:
    """Return the class identifier for an effect name, or `None`.

    Args:
        wled_name: The name WLED reports.

    Returns:
        A PascalCase identifier, or `None` if the name has no letters or
        digits.
    """
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", wled_name.replace("+", " Plus ")) if p]
    if not parts:
        return None
    ident = "".join(p[0].upper() + p[1:] for p in parts)
    if ident[0].isdigit():
        ident = "Fx" + ident
    return ident + "_" if keyword.iskeyword(ident) else ident


_RESERVED_PARAM_NAMES = {n for n in dir(Effect) if not n.startswith("_")}


def _param_name(label: str, slot: str) -> str:
    """Return the keyword-argument name for one control.

    Args:
        label: The control's label, as `parse_effect_metadata()` reports
            it.
        slot: The control's slot key (`sx`, ..., `o3`).

    Returns:
        A snake_case identifier; the slot key itself if the label has no
        letters or digits.
    """
    if label == _DEFAULT_LABEL_BY_SLOT[slot]:
        return _CANONICAL_PARAM_NAMES[slot]
    text = label.replace("+/-", " ")
    text = re.sub(r"#\s*of\b", " num ", text).replace("#", " num ")
    text = re.sub(r"%\s*of\b", " pct ", text).replace("%", " pct ")
    words = [w.lower() for w in re.split(r"[^0-9A-Za-z]+", text) if w]
    if not words:
        return slot
    # A leading number token ("2D Blur") moves to the end: blur_2d.
    while words[0][0].isdigit() and len(words) > 1:
        words = words[1:] + words[:1]
    ident = "_".join(words)
    if ident[0].isdigit():
        ident = "p" + ident
    if keyword.iskeyword(ident) or ident in _RESERVED_PARAM_NAMES:
        ident += "_"
    return ident


def _params_from_metadata(meta: dict) -> dict[str, EffectParam]:
    """Build an effect's `EffectParam`s from its `parse_effects()` entry.

    Args:
        meta: One `parse_effects()` entry.

    Returns:
        `{name: EffectParam}` in slot order. Two labels that produce the
        same name, or a name that is another slot's key, fall back to
        the slot key.
    """
    if meta["declared"]:
        labels = {slot: p["label"] for slot, p in meta["params"].items()}
    else:
        labels = {slot: _DEFAULT_LABEL_BY_SLOT[slot] for slot in _UNDECLARED_SLOTS}
    params: dict[str, EffectParam] = {}
    for slot, label in labels.items():
        name = _param_name(label, slot)
        if name in params or (name in _PARAM_FIELDS and name != slot):
            name = slot
        params[name] = EffectParam(name=name, slot=slot, label=label, default=_slot_defaults(meta)[slot])
    return params


def _slot_defaults(meta: dict) -> dict[str, Union[int, bool]]:
    """Return what WLED loads into every effect slot when it switches to an effect.

    Each of `sx` to `o3` takes the effect's fxdata default, or the
    firmware's fallback where it has none (`_FIRMWARE_DEFAULTS`), as
    `Segment::setMode()` does, whether or not the effect declares the
    control: some effects read controls they don't declare.

    Args:
        meta: One `parse_effects()` entry.

    Returns:
        `{slot: value}` for all eight slots, checkboxes as bools.
    """
    out: dict[str, Union[int, bool]] = {}
    for slot, fallback in _FIRMWARE_DEFAULTS.items():
        try:
            value = int(meta["defaults"][slot])
        except (KeyError, ValueError):
            value = fallback
        out[slot] = bool(value) if slot in _CHECKBOX_SLOTS else value
    return out


def _int_defaults(raw: Mapping[str, str]) -> dict[str, int]:
    """Return the fxdata defaults whose values parse as ints."""
    out = {}
    for k, v in raw.items():
        try:
            out[k] = int(v)
        except ValueError:
            continue
    return out


def _runtime_class(
    key: str, wled_name: str, params: dict[str, EffectParam], meta: Optional[dict], where: str
) -> type[Effect]:
    """Build a class for an effect `effect_defs` doesn't know.

    Args:
        key: The class name.
        wled_name: The name WLED reports.
        params: The effect's controls.
        meta: The effect's `parse_effects()` entry, or `None` to keep the
            base class's metadata.
        where: Where the effect lives, for the class docstring.

    Returns:
        A frozen, keyword-only dataclass like the generated ones.
    """
    namespace: dict[str, Any] = {"wled_name": wled_name, "key": key, "params": params}
    if meta is not None:
        namespace.update(
            declared=meta["declared"],
            uses_palette="palette" in meta or not meta["declared"],
            colors=(
                {int(k[-1]): v["label"] for k, v in meta["colors"].items()}
                if meta["declared"]
                else {0: "Fx", 1: "Bg", 2: "Cs"}
            ),
            flags=frozenset(f["code"] for f in meta["flags"]),
            wled_defaults=_int_defaults(meta["defaults"]),
        )
    cls = dataclasses.make_dataclass(
        key,
        [
            (name, Optional[bool] if p.kind == "checkbox" else Optional[int], dataclasses.field(default=None))
            for name, p in params.items()
        ],
        bases=(Effect,),
        frozen=True,
        eq=False,
        repr=False,
        kw_only=True,
        namespace=namespace,
    )
    cls.__module__ = __name__
    lines = [f"{wled_name} ({where})."]
    if params:
        lines += ["", "Args:"]
        lines += [
            f"    {p.name}: {p.label}, "
            + ("True/False" if p.kind == "checkbox" else f"0-{p.max}")
            + f" (default {p.default})."
            for p in params.values()
        ]
    cls.__doc__ = "\n".join(lines)
    return cls


@dataclasses.dataclass(frozen=True)
class _LiveEffect:
    """One effect as a controller reports it."""

    fx_id: int
    params: Mapping[str, EffectParam]
    slot_defaults: Mapping[str, Union[int, bool]]
    """What the firmware loads into each slot on switching to the effect."""
    palette_default: Optional[int]
    """The effect's fxdata `pal` default, if it names one."""

    def param_for(self, name: str, *classes: type[Effect]) -> Optional[EffectParam]:
        """Return the controller's control for a parameter name, or `None`.

        Tries the name, then any older name the given classes record for
        it (`EffectParam.formerly`).
        """
        candidates = [name]
        for cls in classes:
            p = cls.params.get(name)
            if p is not None:
                candidates += p.formerly
        return next((self.params[c] for c in candidates if c in self.params), None)


class EffectCatalog:
    """The effects one controller, or a whole installation, offers.

    Get one from `Device.fx` or `Installation.fx` (both are the
    `effect_defs.Effects` subclass, which declares every generated class
    for editors). Look effects up by attribute (`fx.Rainbow`), by WLED
    name or identifier (`fx["Sparkle+"]`) or, on a device's catalog, by
    effect id (`fx[9]`). Iterating yields the classes.

    Both attributes hold a catalog that builds itself on first use, so
    connecting stays fast and notebook completion (`inst.fx.<Tab>`) can
    list the effects without running a property.
    """

    def __init__(
        self,
        classes: list[type[Effect]],
        label: str,
        *,
        live: Optional[Mapping[type[Effect], _LiveEffect]] = None,
        version: Optional[str] = None,
    ):
        """Initialize from effect classes.

        Prefer `Device.fx` and `Installation.fx`, which build catalogs on
        first use.

        Args:
            classes: Every effect class offered, in id order on a device.
            label: The controller or installation name, for messages.
            live: For one controller's catalog, `{class: how that
                controller reports it}`. Defaults to none, meaning an
                installation-wide catalog.
            version: The controller's firmware version, for messages.
        """
        self._loader: Optional[Callable[[], "EffectCatalog"]] = None
        self._index(classes, label, live, version)

    @classmethod
    def lazy(cls, loader: Callable[[], "EffectCatalog"]) -> "EffectCatalog":
        """Return a catalog that calls `loader` the first time it's used.

        Args:
            loader: Builds the real catalog (`from_metadata()` or
                `merge()`).

        Returns:
            A catalog that becomes `loader()`'s on first use.
        """
        catalog = cls.__new__(cls)
        catalog._loader = loader
        return catalog

    def _ensure(self) -> None:
        """Build a lazy catalog's classes, once."""
        loader = self.__dict__.get("_loader")
        if loader is not None:
            built = loader()
            built._ensure()
            self.__dict__.update(built.__dict__)
            self._loader = None

    def _index(self, classes, label, live, version) -> None:
        """Store the classes and build the lookup tables."""
        self.label = label
        """The controller's name (or IP), or `"installation"`."""
        self.version = version
        """The controller's firmware version, or `None` (installation)."""
        self._classes = list(classes)
        self._live = dict(live) if live is not None else None
        self._by_name: dict[str, type[Effect]] = {c.wled_name: c for c in classes}
        counts: dict[str, int] = {}
        for c in classes:
            counts[c.key] = counts.get(c.key, 0) + 1
        self._by_key = {c.key: c for c in classes if counts[c.key] == 1}
        self._by_id = {e.fx_id: c for c, e in (self._live or {}).items()}

    @property
    def _device(self) -> bool:
        return self._live is not None

    @classmethod
    def from_metadata(
        cls, effects: Mapping[int, dict], label: str, version: Optional[str] = None
    ) -> "EffectCatalog":
        """Build one controller's catalog from its parsed fxdata.

        Effects `effect_defs` knows use its classes; others get a class
        built from the controller's metadata.

        Args:
            effects: `parse_effects()` output for the controller.
            label: The controller's name (or IP), for messages.
            version: The controller's firmware version (`info.ver`), for
                messages. Defaults to unknown.

        Returns:
            The catalog.
        """
        from wled_conductor.effect_defs import EFFECTS

        known = {c.wled_name: c for c in EFFECTS}
        name_counts: dict[str, int] = {}
        for meta in effects.values():
            name_counts[meta["name"]] = name_counts.get(meta["name"], 0) + 1
        classes, live = [], {}
        for fx_id, meta in sorted(effects.items()):
            key = _class_name(meta["name"])
            if key is None or name_counts[meta["name"]] > 1:
                continue
            params = _params_from_metadata(meta)
            effect = known.get(meta["name"]) or _runtime_class(
                key, meta["name"], params, meta, f"effect {fx_id} on {label}"
            )
            classes.append(effect)
            live[effect] = _LiveEffect(
                fx_id=fx_id,
                params=params,
                slot_defaults=_slot_defaults(meta),
                palette_default=_int_defaults(meta["defaults"]).get("pal"),
            )
        return cls(classes, label, live=live, version=version)

    @classmethod
    def merge(cls, catalogs: Mapping[str, "EffectCatalog"]) -> "EffectCatalog":
        """Merge controllers' catalogs into one installation-wide catalog.

        Offers every effect at least one controller has. Generated
        classes are shared as they are; runtime classes of the same name
        are merged into one taking every controller's parameters.

        Args:
            catalogs: `{ctrl_name: catalog}`.

        Returns:
            The installation-wide catalog, with no effect ids.
        """
        from wled_conductor.effect_defs import EFFECTS

        generated = set(EFFECTS)
        classes: list[type[Effect]] = []
        runtime: dict[str, list[tuple[str, type[Effect]]]] = {}
        for ctrl, catalog in catalogs.items():
            catalog._ensure()
            for c in catalog._classes:
                if c in generated:
                    if c not in classes:
                        classes.append(c)
                else:
                    runtime.setdefault(c.wled_name, []).append((ctrl, c))
        taken = {c.key for c in classes}
        order = {slot: i for i, slot in enumerate(_PARAM_FIELDS)}
        for name, members in runtime.items():
            if members[0][1].key in taken:
                continue
            params: dict[str, EffectParam] = {}
            for _, c in members:
                for pname, p in c.params.items():
                    params.setdefault(pname, p)
            params = dict(sorted(params.items(), key=lambda kv: order[kv[1].slot]))
            first = members[0][1]
            merged = _runtime_class(
                first.key, name, params, None, "on " + ", ".join(ctrl for ctrl, _ in members)
            )
            for attr in ("declared", "uses_palette", "colors", "flags", "wled_defaults"):
                setattr(merged, attr, getattr(first, attr))
            classes.append(merged)
        return cls(classes, "installation")

    def __getattr__(self, name: str) -> type[Effect]:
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
        """Explain why an effect isn't here."""
        from wled_conductor.effect_defs import EFFECTS

        where = self.label + (f" (WLED {self.version})" if self.version else "")
        known = next((c for c in EFFECTS if name in (c.key, c.wled_name)), None)
        if known is not None:
            span = f"WLED {known.since}" + (f"-{known.until}" if known.until else "+")
            if not self._device:
                return f"no controller reports {known.key} ({span})"
            return f"{where} doesn't report {known.key} ({span})"
        close = difflib.get_close_matches(name, self._by_key, n=3)
        hint = f"; did you mean {', '.join(close)}?" if close else ""
        return f"{where} has no effect {name!r}{hint}"

    def __getitem__(self, key: Union[str, int]) -> type[Effect]:
        """Return an effect class by WLED name, identifier or effect id.

        Args:
            key: A WLED name (`"Sparkle+"`), an identifier
                (`"SparklePlus"`), or an effect id (a device's catalog
                only).

        Returns:
            The effect class.

        Raises:
            KeyError: If no effect matches.
            TypeError: If an id is used on an installation-wide catalog.
        """
        self._ensure()
        if isinstance(key, int) and not isinstance(key, bool):
            if not self._device:
                raise TypeError(
                    "effect ids differ between controllers; look effects up "
                    "by name on an installation, or by id on a device's catalog"
                )
            if key in self._by_id:
                return self._by_id[key]
            raise KeyError(f"{self.label} has no effect id {key}")
        if key in self._by_name:
            return self._by_name[key]
        if key in self._by_key:
            return self._by_key[key]
        raise KeyError(self._missing(key))

    def __contains__(self, key: object) -> bool:
        try:
            self[key]  # type: ignore[index]
        except (KeyError, TypeError):
            return False
        return True

    def __iter__(self) -> Iterator[type[Effect]]:
        self._ensure()
        return iter(self._classes)

    def __len__(self) -> int:
        self._ensure()
        return len(self._classes)

    def __dir__(self) -> list[str]:
        self._ensure()
        return sorted(set(super().__dir__()) | set(self._by_key))

    def __repr__(self) -> str:
        self._ensure()
        return f"<EffectCatalog {self.label}: {len(self)} effects>"

    def _live_for(self, effect: Union[Effect, type[Effect]]) -> tuple[type[Effect], _LiveEffect]:
        """Return this controller's class and record for an effect.

        Raises:
            TypeError: On an installation-wide catalog.
            ValueError: If this controller doesn't report the effect.
        """
        self._ensure()
        if not self._device:
            raise TypeError(
                "an installation-wide effect resolves per controller; "
                "use a device's catalog (inst.p0.fx.seg_fields(...))"
            )
        cls = effect if isinstance(effect, type) else type(effect)
        local = cls if cls in self._live else self._by_name.get(cls.wled_name) or self._by_key.get(cls.key)
        if local is None:
            raise ValueError(self._missing(cls.wled_name))
        return local, self._live[local]

    def id_of(self, effect: Union[Effect, type[Effect]]) -> int:
        """Return this controller's effect id for an effect.

        Args:
            effect: An effect value or class.

        Returns:
            The id WLED uses for it on this controller.

        Raises:
            ValueError: If this controller doesn't report the effect.
            TypeError: On an installation-wide catalog.
        """
        return self._live_for(effect)[1].fx_id

    def params_of(self, effect: Union[Effect, type[Effect]]) -> dict[str, EffectParam]:
        """Return the parameters this controller's firmware has for an effect.

        Keyed by the class's parameter names, with this controller's
        slots, labels and defaults.

        Args:
            effect: An effect value or class.

        Returns:
            `{name: EffectParam}`.

        Raises:
            ValueError: If this controller doesn't report the effect.
            TypeError: On an installation-wide catalog.
        """
        local, live = self._live_for(effect)
        return {self._class_name_for(local, n): p for n, p in live.params.items()}

    @staticmethod
    def _class_name_for(cls: type[Effect], live_name: str) -> str:
        """Return the class's name for a controller's parameter name."""
        if live_name in cls.params:
            return live_name
        return next((n for n, p in cls.params.items() if live_name in p.formerly), live_name)

    def seg_fields(self, effect: Effect) -> dict[str, Union[int, bool]]:
        """Return the `Segment` fields an effect value sets on this controller.

        What `Device.set_effect()` queues: the controller's effect id
        plus a slot key per set parameter. A `defaults()` value also
        sets every other effect slot (`sx` to `o3`, declared or not) to
        what the firmware loads when WLED's UI switches to the effect,
        and `defaults(with_palette=True)` sets `pal` to the effect's
        default palette where it has one.

        Args:
            effect: An effect value from any catalog.

        Returns:
            `{"fx": id, slot: value, ...}`.

        Raises:
            ValueError: If the controller lacks the effect, lacks a set
                parameter, or the value is out of range there.
            TypeError: On an installation-wide catalog, or if a value has
                the wrong type.
        """
        local, live = self._live_for(effect)
        where = self.label + (f" (WLED {self.version})" if self.version else "")
        fields: dict[str, Union[int, bool]] = {"fx": live.fx_id}
        for name, value in effect.values.items():
            param = live.param_for(name, type(effect), local)
            if param is None:
                takes = sorted(self._class_name_for(local, n) for n in live.params)
                raise ValueError(
                    f"{where}: {local.wled_name} has no parameter {name!r}; "
                    f"it takes {takes or 'none'}"
                )
            param.check(value, local.key)
            fields[param.slot] = value
        if effect.uses_defaults:
            for slot, value in live.slot_defaults.items():
                fields.setdefault(slot, value)
            if effect.with_palette and live.palette_default is not None:
                fields["pal"] = live.palette_default
        return fields

    def from_segment(self, seg) -> Optional[Effect]:
        """Return the effect a segment is running, as a value.

        Every parameter the controller's firmware has for the effect is
        set from the segment, so the value reproduces the segment's
        effect settings.

        Args:
            seg: A `Segment` from this controller.

        Returns:
            The value, or `None` if the segment's `fx` isn't an effect in
            this catalog (unset, a step/random sentinel, or a reserved
            id).

        Raises:
            TypeError: On an installation-wide catalog.
        """
        self._ensure()
        if not self._device:
            raise TypeError("use a device's catalog: segments hold that controller's effect ids")
        cls = self._by_id.get(seg.fx) if isinstance(seg.fx, int) else None
        if cls is None:
            return None
        values = {}
        for live_name, p in self._live[cls].params.items():
            name = self._class_name_for(cls, live_name)
            if name not in cls.params:
                continue
            v = getattr(seg, p.slot, None)
            if p.kind == "checkbox" and isinstance(v, (bool, int)):
                values[name] = bool(v)
            elif p.kind == "slider" and isinstance(v, int) and not isinstance(v, bool):
                values[name] = min(max(v, 0), p.max)
        return cls(**values)
