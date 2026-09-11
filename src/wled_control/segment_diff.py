"""Structured segment/state diff -- roadmap item 14, built from the Phase 0
field audit (``claude/wled-config-field-audit.md`` in the project docs).

Replaces the old ``Segment._attr_equality()`` (a bare per-field ``==`` with
no callers). A difference between two segments isn't one thing: what it
*means* depends on which field differs, on which of three contexts the two
sides come from, and on what the active effect / the segment's light
capabilities make visible. So a diff here is a list of per-field records,
each carrying a verdict, rather than a bool.

Contexts (``DiffKind``, audit decision 1):

- ``LAYOUT`` -- an authored layout entry (side A) vs a live segment on the
  same device (side B). Structure only (audit decision 3): geometry,
  ``rev``/``mi``/``grp``/``spc``/``of``/``bm`` (+ 2D), and the name.
  Appearance is out of scope.
- ``LIVE`` -- the same segment on the same device at two different times
  (a ``snapshot()``/``state_history`` entry vs now). Everything that
  renders is in scope; a geometry change means "not the same segment any
  more" (``BLOCK``).
- ``LOOK`` -- two authored appearances (preset vs preset, a replay source
  vs a target). The only kind that may be cross-device: two different
  ``DiffContext.identity`` values make it cross-device, and then ``fx``
  is compared by effect name and ``pal`` by palette identity.

Verdicts (``Verdict``): ``IGNORE`` (differs, but invisible -- a dormant
effect parameter, a transient flag), ``INFO`` (worth surfacing, never
blocks, and never makes two things unequal -- ``.equal``/``.matches``
count only ``PER_DEVICE`` and above, so e.g. an overlay's ``bm`` on a
pre-16 controller that doesn't report ``bm`` still matches), ``PER_DEVICE`` (legitimate per-controller tuning, e.g. segment
``bri``, audit decision 2), ``UNRESOLVED`` (can't tell whether the two
values are the same thing -- a custom palette across devices, a kelvin
colour), ``DRIFT`` (probably changed outside wled_control), ``BLOCK`` (not
the same segment at all).

The one rule for missing context: context may only *suppress* a
difference when it positively says the field is dormant (effect metadata
declares the effect doesn't use it; ``lc`` says the segment has no RGB).
Missing or undeclared context never suppresses -- the field is compared
and the reason says its relevance is unknown. A false drift is visible and
explainable; a false ignore is silent.

Effect-relative fields (``sx``...``o3``, ``si``, ``pal``, colour slots) are
compared as values only when both sides run the same effect. When the
effect itself changed, ``fx`` carries the verdict; a change to something
the effect now running on side b uses is still reported, as ``INFO``
("changed along with the effect"), and anything b's effect doesn't use is
``IGNORE``.

Pure module: no I/O, no ``Device`` import. ``Device.diff_context()`` builds
a ``DiffContext`` from a ``/json`` response; ``Device.changes_since()`` and
``Installation.layout_drift()`` are the first consumers. ``layout_drift()``
also compares what was last pushed (``device_state.AppliedLayout``) with
the current CFG via ``layout_entries_changes()`` -- a plain comparison of
the two sides' ``layout_command_fields()``, since both are exactly what
``set_layout()`` sends.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Optional, Union

from .models import Segment, State, _parse_wled_version


class Verdict(str, Enum):
    IGNORE = "ignore"
    INFO = "info"
    PER_DEVICE = "per-device"
    UNRESOLVED = "unresolved"
    DRIFT = "drift"
    BLOCK = "block"

    @property
    def severity(self) -> int:
        return _SEVERITY[self]


_SEVERITY = {
    Verdict.IGNORE: 0,
    Verdict.INFO: 1,
    Verdict.PER_DEVICE: 2,
    Verdict.UNRESOLVED: 3,
    Verdict.DRIFT: 4,
    Verdict.BLOCK: 5,
}


class DiffKind(str, Enum):
    LAYOUT = "layout"
    LOOK = "look"
    LIVE = "live"


class Category(str, Enum):
    GEOMETRY = "geometry"
    STRUCTURAL = "structural"
    APPEARANCE = "appearance"
    TRANSIENT = "transient"
    LABEL = "label"
    STATE = "state"


# WLED's Segment constructor defaults for the per-segment render transform
# (FX.h, identical on 0.14.4 / 0.15.0 / 16.0.1). The single definition of
# "firmware default" for layouts: Device.stage_layout() sends these for any
# field a layout entry leaves unset, and a LAYOUT diff normalizes an unset
# entry field to the same value, so the diff compares against exactly what
# set_layout() would push.
STRUCTURAL_DEFAULTS: dict[str, Any] = {
    "rev": False,
    "mi": False,
    "grp": 1,
    "spc": 0,
    "of": 0,
    "bm": 0,
}
# 2D-only structural fields: sent by set_layout() only when an entry sets
# them, never defaulted.
STRUCTURAL_2D: tuple[str, ...] = ("startY", "stopY", "rY", "mY", "tp", "m12")

EFFECT_PARAMS: tuple[str, ...] = ("sx", "ix", "c1", "c2", "c3", "o1", "o2", "o3")

# Light-capability bits (lc): bit0 RGB, bit1 white, bit2 CCT.
LC_RGB, LC_WHITE, LC_CCT = 0x01, 0x02, 0x04


def layout_command_fields(name: str, seg: Segment) -> dict[str, Any]:
    """The fields ``set_layout()`` sends for one layout entry: geometry,
    the CFG name as ``n`` (the CFG always wins, audit decision 4), every
    ``STRUCTURAL_DEFAULTS`` field (the entry's value, else the firmware
    default), and any 2D structural field the entry sets. Shared by
    ``Device.stage_layout()`` and the ``LAYOUT`` diff so the two can't
    disagree about what a layout means."""
    fields: dict[str, Any] = {"start": seg.start, "stop": seg.stop, "n": name}
    for attr, default in STRUCTURAL_DEFAULTS.items():
        value = getattr(seg, attr)
        fields[attr] = default if value is None else value
    for attr in STRUCTURAL_2D:
        value = getattr(seg, attr)
        if value is not None:
            fields[attr] = value
    return fields


# --- the rules table ---------------------------------------------------------


@dataclass(frozen=True)
class FieldRule:
    """One row of the Phase 0 audit table: the field's category and the
    verdict a (relevant, normalized) difference gets in each context --
    ``None`` means the field is out of scope in that context (not compared,
    no record). ``gate`` names the relevance check applied before the
    verdict (``"param"``, ``"audio"``, ``"palette"``, ``"color"``,
    ``"cct"``); ``matrix_only`` fields are skipped unless a side is 2D."""

    category: Category
    layout: Optional[Verdict]
    look: Optional[Verdict]
    live: Optional[Verdict]
    gate: Optional[str] = None
    matrix_only: bool = False

    def verdict_for(self, kind: DiffKind) -> Optional[Verdict]:
        return {DiffKind.LAYOUT: self.layout, DiffKind.LOOK: self.look, DiffKind.LIVE: self.live}[kind]


_D, _I, _B, _P, _X = Verdict.DRIFT, Verdict.INFO, Verdict.BLOCK, Verdict.PER_DEVICE, Verdict.IGNORE
_G, _S, _A, _T, _L = (
    Category.GEOMETRY,
    Category.STRUCTURAL,
    Category.APPEARANCE,
    Category.TRANSIENT,
    Category.LABEL,
)

# Order is comparison/report order. Never compared anywhere: len (derived
# from start/stop), lc (read-only; it's context, not content), and the
# write-only commands rpt/i/fxdef/lx/ly.
FIELD_RULES: dict[str, FieldRule] = {
    # geometry / identity
    "start": FieldRule(_G, layout=_D, look=None, live=_B),
    "stop": FieldRule(_G, layout=_D, look=None, live=_B),
    "startY": FieldRule(_G, layout=_D, look=None, live=_B, matrix_only=True),
    "stopY": FieldRule(_G, layout=_D, look=None, live=_B, matrix_only=True),
    # structural render transform
    "grp": FieldRule(_S, layout=_D, look=_D, live=_D),
    "spc": FieldRule(_S, layout=_D, look=_D, live=_D),
    "of": FieldRule(_S, layout=_D, look=_D, live=_D),
    "rev": FieldRule(_S, layout=_D, look=_D, live=_D),
    "mi": FieldRule(_S, layout=_D, look=_D, live=_D),
    "rY": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "mY": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "tp": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "m12": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "bm": FieldRule(_S, layout=_D, look=_D, live=_D),
    # labels
    "n": FieldRule(_L, layout=_D, look=_I, live=_D),
    # UI-only segment set; set_layout() doesn't send it, so not a layout field
    "set": FieldRule(_L, layout=None, look=None, live=_I),
    # appearance (effect-relative / capability-gated)
    "fx": FieldRule(_A, layout=None, look=_D, live=_D),
    **{p: FieldRule(_A, layout=None, look=_D, live=_D, gate="param") for p in EFFECT_PARAMS},
    "si": FieldRule(_A, layout=None, look=_D, live=_D, gate="audio"),
    "pal": FieldRule(_A, layout=None, look=_D, live=_D, gate="palette"),
    "col": FieldRule(_A, layout=None, look=_D, live=_D, gate="color"),
    "cct": FieldRule(_A, layout=None, look=_D, live=_D, gate="cct"),
    # per-location tuning (audit decision 2): never a look difference
    "bri": FieldRule(_A, layout=None, look=_P, live=_D),
    # transient
    "on": FieldRule(_T, layout=None, look=_D, live=_I),
    "frz": FieldRule(_T, layout=None, look=None, live=_I),
    "sel": FieldRule(_T, layout=None, look=None, live=_X),
}

# State-level fields (audit "State fields" table). Global look fields are
# DRIFT in LOOK/LIVE; per-device settings riding on state are INFO;
# runtime status (ps/pl/live/lor/mainseg/ledmap/...) and write-only
# commands are never compared.
STATE_RULES: dict[str, dict[DiffKind, Verdict]] = {
    "on": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "bri": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "transition": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "bs": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "nl": {DiffKind.LIVE: _I},
    "udpn": {DiffKind.LIVE: _I},
}


# --- context -----------------------------------------------------------------


@dataclass(frozen=True)
class DiffContext:
    """What one side of a comparison needs besides the segment itself.
    Build it with ``DiffContext.from_json()`` (or ``Device.diff_context()``)
    from ONE ``/json`` response: ``info.leds.seglc`` is positional over
    that same response's active segments, so pairing it with segments from
    a different fetch would mislabel them.

    Every field is optional; a missing one only ever means "don't gate on
    this", never "treat as dormant".
    """

    label: str = "?"
    identity: Optional[str] = None
    version: Optional[tuple[int, int, int]] = None
    led_count: Optional[int] = None
    is_matrix: bool = False
    name_max_len: Optional[int] = None
    effects: Mapping[int, dict] = field(default_factory=dict)
    builtin_palette_count: Optional[int] = None
    mutable_palettes: Mapping[int, str] = field(default_factory=dict)
    seg_lc: Mapping[int, int] = field(default_factory=dict)
    device_lc: Optional[int] = None
    # Item 8 hook: a callable returning a cross-device identity for a
    # custom/usermod palette id (e.g. a content hash). Unset today, so
    # cross-device custom palettes are UNRESOLVED.
    palette_identity: Optional[Callable[[int], Any]] = None

    @classmethod
    def from_json(
        cls,
        base: dict,
        *,
        effects: Optional[Mapping[int, dict]] = None,
        label: str = "?",
        identity: Optional[str] = None,
        mutable_palettes: Optional[Mapping[int, str]] = None,
    ) -> "DiffContext":
        """From a ``GET /json`` response (``state`` + ``info`` + ``palettes``).
        ``effects`` is ``parse_effects()`` output (``Device._effects_metadata``);
        ``mutable_palettes`` is ``{id: "custom"|"usermod"}`` (from
        ``DevicePalettes``' classification) -- when omitted, only ids below
        the built-in count are treated as built-in and anything else as
        custom, which is the same split."""
        info = base.get("info") or {}
        leds = info.get("leds") or {}
        segs = ((base.get("state") or {}).get("seg")) or []
        seg_lc: dict[int, int] = {}
        seglc = leds.get("seglc")
        # seglc: one entry per ACTIVE segment, in order (json.cpp
        # serializeInfo, 0.14.0-16.0.1); state.seg lists the same active
        # segments in the same order -- only trust it if the counts agree.
        use_seglc = isinstance(seglc, list) and len(seglc) == len(segs)
        for k, s in enumerate(segs):
            sid = s.get("id", k)
            if s.get("lc") is not None:
                seg_lc[sid] = s["lc"]
            elif use_seglc:
                seg_lc[sid] = seglc[k]
        arch = str(info.get("arch") or "").lower()
        name_max = 32 if arch.startswith("esp8266") else 64 if arch.startswith("esp32") else None
        palettes = base.get("palettes")
        return cls(
            label=label,
            identity=identity,
            version=_parse_wled_version(info.get("ver")),
            led_count=leds.get("count"),
            is_matrix=bool(leds.get("matrix")),
            name_max_len=name_max,
            effects=dict(effects or {}),
            builtin_palette_count=len(palettes) if isinstance(palettes, list) else None,
            mutable_palettes=dict(mutable_palettes or {}),
            seg_lc=seg_lc,
            device_lc=leds.get("lc"),
        )

    def lc_for(self, seg: Segment) -> Optional[int]:
        """Light capabilities for ``seg``: its own ``lc`` (16+), else this
        context's ``seglc`` entry for its id, else ``None`` (unknown).
        The device-wide ``info.leds.lc`` is an OR over segments, so it can
        only prove absence (a bit clear there is clear everywhere)."""
        if seg.lc is not None:
            return seg.lc
        return self.seg_lc.get(seg.id)

    def capability(self, seg: Segment, bit: int) -> Optional[bool]:
        """True/False if known, None if unknown."""
        lc = self.lc_for(seg)
        if lc is not None:
            return bool(lc & bit)
        if self.device_lc is not None and not (self.device_lc & bit):
            return False
        return None

    def effect_name(self, fx: Any) -> Optional[str]:
        meta = self.effects.get(fx) if isinstance(fx, int) else None
        return meta.get("name") if meta else None

    def palette_kind(self, pal: int) -> Optional[str]:
        """``"builtin"``, ``"custom"``/``"usermod"``, or None if unknown."""
        if pal in self.mutable_palettes:
            return self.mutable_palettes[pal]
        if self.builtin_palette_count is not None:
            return "builtin" if pal < self.builtin_palette_count else "custom"
        return None


# --- effect relevance ----------------------------------------------------------


@dataclass(frozen=True)
class EffectRelevance:
    """What an effect uses, from ``/json/fxdata``. ``None`` in a field means
    unknown (compare it)."""

    params: frozenset
    colors: frozenset
    palette: bool
    audio: Optional[bool]
    declared: bool


def effect_relevance(meta: Optional[dict], fx_id: Optional[int]) -> Optional[EffectRelevance]:
    """Relevance for one effect's parsed metadata, or None if there's no
    metadata at all (unknown effect id / no fxdata).

    An undeclared effect (empty fxdata string -- e.g. Solid, Oscillate on
    16.0.1) isn't "uses nothing": WLED's own UI (``index.js``,
    ``controlDefined = fxdata[idx].length``) then shows speed + intensity
    (all five sliders for ids >= 128), all three colour slots and the
    palette. That fallback is used here too; audio relevance stays unknown.
    """
    if meta is None:
        return None
    declared = meta.get("declared", bool(meta.get("raw")))
    if not declared:
        n_sliders = 2 if (fx_id is None or fx_id < 128) else 5
        return EffectRelevance(
            params=frozenset(EFFECT_PARAMS[:n_sliders]),
            colors=frozenset({0, 1, 2}),
            palette=True,
            audio=None,
            declared=False,
        )
    colors = frozenset(int(k[3:]) for k in (meta.get("colors") or {}))
    flags = {f.get("code") for f in (meta.get("flags") or [])}
    return EffectRelevance(
        params=frozenset(meta.get("params") or {}),
        colors=colors,
        palette="palette" in meta,
        audio=bool(flags & {"v", "f"}),
        declared=True,
    )


def _union_relevance(a: Optional[EffectRelevance], b: Optional[EffectRelevance]) -> Optional[EffectRelevance]:
    if a is None or b is None:
        return None  # one side unknown -> unknown
    audio = None if a.audio is None or b.audio is None else (a.audio or b.audio)
    return EffectRelevance(
        params=a.params | b.params,
        colors=a.colors | b.colors,
        palette=a.palette or b.palette,
        audio=audio,
        declared=a.declared and b.declared,
    )


# --- normalization -------------------------------------------------------------


class _Unresolvable:
    """A value that can't be normalized without firmware state (random
    colour, kelvin colour, a step sentinel like ``"~"``)."""

    def __init__(self, raw: Any, why: str):
        self.raw, self.why = raw, why

    def __repr__(self) -> str:
        return f"<{self.raw!r}: {self.why}>"


def _norm_offset(of: Any, start: Any, stop: Any) -> Any:
    """Firmware's ``of`` normalization (json.cpp deserializeSegment,
    identical 0.14.4 / 0.15.0 / 16.0.1): relative to the physical length
    ``stop - start``; ``|of| > len-1`` wraps, a negative offset counts from
    the end, and the result is clamped to ``len-1``."""
    if not isinstance(of, int) or not isinstance(start, int) or not isinstance(stop, int):
        return of
    length = stop - start if stop > start else 1
    off_abs = abs(of)
    if off_abs > length - 1:
        off_abs %= length
    if of < 0:
        off_abs = length - off_abs
    if stop > start and off_abs > length - 1:
        off_abs = length - 1
    return off_abs


def _norm_color_slot(v: Any) -> Any:
    """One ``col`` slot -> an (r, g, b, w-or-None) tuple, black for kelvin
    0, or ``_Unresolvable``. ``w`` is None when the slot carried no white
    channel (controller without one reports 3-element arrays)."""
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        if not v:
            return None
        vals = [int(x) for x in v][:4]
        rgb = (vals + [0, 0, 0])[:3]
        return (rgb[0], rgb[1], rgb[2], vals[3] if len(vals) > 3 else None)
    if isinstance(v, str):
        if v == "r":
            return _Unresolvable(v, "random colour")
        h = v.lstrip("#")
        try:
            c = int(h, 16)
        except ValueError:
            return _Unresolvable(v, "not a hex colour")
        if len(h) == 6:
            return ((c >> 16) & 255, (c >> 8) & 255, c & 255, None)
        if len(h) == 8:  # colorFromHexString(): RRGGBBWW
            return ((c >> 24) & 255, (c >> 16) & 255, (c >> 8) & 255, c & 255)
        return _Unresolvable(v, "hex colour must be 6 or 8 digits")
    if isinstance(v, int):
        return (0, 0, 0, 0) if v == 0 else _Unresolvable(v, "kelvin colour (needs firmware's colorKtoRGB)")
    if isinstance(v, dict):
        if {"r", "g", "b"} <= v.keys():
            return (v["r"], v["g"], v["b"], v.get("w"))
        return _Unresolvable(v, "partial channel object depends on the current colour")
    return _Unresolvable(v, "unrecognized colour")


def _colors_equal(a: Any, b: Any) -> bool:
    if a is None or b is None or isinstance(a, _Unresolvable) or isinstance(b, _Unresolvable):
        return a == b
    if a[3] is None or b[3] is None:  # one side has no white channel
        return a[:3] == b[:3]
    return a == b


def _clamp(v: Any, lo: int, hi: int) -> Any:
    return max(lo, min(hi, v)) if isinstance(v, int) and not isinstance(v, bool) else v


# --- records -------------------------------------------------------------------


@dataclass(frozen=True)
class FieldDiff:
    """One field that differs. ``a``/``b`` are normalized values (``None``
    = not reported/authored on that side). ``field`` is ``"col[1]"`` for a
    colour slot."""

    field: str
    category: Category
    verdict: Verdict
    a: Any
    b: Any
    reason: str = ""

    def __str__(self) -> str:
        why = f" -- {self.reason}" if self.reason else ""
        return f"{self.field}: {self.a!r} -> {self.b!r} [{self.verdict.value}]{why}"


def _counts(r: FieldDiff) -> bool:
    """Does this record make two things unequal? ``INFO`` and ``IGNORE``
    don't: they're shown (``INFO``) or explained (``IGNORE``), not counted."""
    return r.verdict.severity > Verdict.INFO.severity


def _worst(records: Iterable[FieldDiff]) -> Optional[Verdict]:
    worst = None
    for r in records:
        if worst is None or r.verdict.severity > worst.severity:
            worst = r.verdict
    return worst


@dataclass(frozen=True)
class SegmentDiff:
    """Every differing field between two segments, one ``FieldDiff`` each.
    Includes ``IGNORE`` records (differs but invisible, with the reason) so
    "why wasn't X flagged?" has an answer; ``significant`` drops them (what
    summaries print). ``counted`` also drops ``INFO`` -- it's what
    ``equal`` looks at."""

    kind: DiffKind
    records: tuple[FieldDiff, ...]
    label_a: str = "a"
    label_b: str = "b"

    @property
    def significant(self) -> tuple[FieldDiff, ...]:
        return tuple(r for r in self.records if r.verdict is not Verdict.IGNORE)

    @property
    def counted(self) -> tuple[FieldDiff, ...]:
        return tuple(r for r in self.records if _counts(r))

    @property
    def equal(self) -> bool:
        """No difference at ``PER_DEVICE`` or above (``INFO`` rows don't
        count)."""
        return not self.counted

    @property
    def worst(self) -> Optional[Verdict]:
        return _worst(self.records)

    @property
    def blocked(self) -> bool:
        return any(r.verdict is Verdict.BLOCK for r in self.records)

    def with_verdict(self, *verdicts: Verdict) -> tuple[FieldDiff, ...]:
        return tuple(r for r in self.records if r.verdict in verdicts)

    def by_category(self) -> dict[Category, list[FieldDiff]]:
        out: dict[Category, list[FieldDiff]] = {}
        for r in self.records:
            out.setdefault(r.category, []).append(r)
        return out

    def __getitem__(self, field_name: str) -> FieldDiff:
        for r in self.records:
            if r.field == field_name:
                return r
        raise KeyError(field_name)

    def __contains__(self, field_name: str) -> bool:
        return any(r.field == field_name for r in self.records)

    def summary(self, include_ignored: bool = False, indent: str = "") -> str:
        rows = self.records if include_ignored else self.significant
        if not rows:
            return f"{indent}(no differences)"
        return "\n".join(f"{indent}{r}" for r in rows)


# --- the diff ------------------------------------------------------------------


def diff_segments(
    a: Segment,
    b: Segment,
    kind: DiffKind,
    ctx_a: Optional[DiffContext] = None,
    ctx_b: Optional[DiffContext] = None,
    *,
    name: Optional[str] = None,
) -> SegmentDiff:
    """Compare two segments field by field (see the module docstring).

    ``LAYOUT``: ``a`` is the layout entry, ``b`` the live segment; ``name``
    is the entry's CFG name (it wins over ``a.n``), and ``a`` is
    normalized through ``layout_command_fields()`` first -- exactly what
    ``set_layout()`` would send. ``LIVE``: same device, so ``ctx_b``
    defaults to ``ctx_a``. ``LOOK``: pass both contexts; different
    ``identity`` values make it cross-device.
    """
    ctx_a = ctx_a or DiffContext(label="a")
    ctx_b = ctx_b or ctx_a
    if kind is DiffKind.LAYOUT:
        entry_name = name if name is not None else a.n
        a = Segment(**{k: v for k, v in layout_command_fields(entry_name, a).items()}, id=a.id)
    cross = (
        kind is DiffKind.LOOK
        and ctx_a.identity is not None
        and ctx_b.identity is not None
        and ctx_a.identity != ctx_b.identity
    )
    is_matrix = ctx_a.is_matrix or ctx_b.is_matrix
    records: list[FieldDiff] = []
    same_effect, fx_reason = _same_effect(a, b, ctx_a, ctx_b, cross)
    rel_b = effect_relevance(ctx_b.effects.get(b.fx) if isinstance(b.fx, int) else None, b.fx)
    if same_effect is False:
        # Different effects: parameters aren't comparable as values, but a
        # change to something the effect now running on b uses is still
        # worth seeing -- gated on b's effect alone, reported as INFO.
        relevance = rel_b
    else:
        relevance = _union_relevance(
            effect_relevance(ctx_a.effects.get(a.fx) if isinstance(a.fx, int) else None, a.fx),
            rel_b,
        )

    for fname, rule in FIELD_RULES.items():
        base_verdict = rule.verdict_for(kind)
        if base_verdict is None:
            continue
        if rule.matrix_only and not is_matrix:
            continue
        va, vb = getattr(a, fname), getattr(b, fname)
        if kind is DiffKind.LAYOUT and va is None:
            continue  # the entry didn't author it (2D fields, set)
        if fname == "col":
            records.extend(_diff_colors(a, b, base_verdict, ctx_a, ctx_b, same_effect, relevance))
            continue
        na, nb = _normalize(fname, va, a, ctx_a, kind, b, ctx_b), _normalize(fname, vb, b, ctx_b, kind, a, ctx_a)
        if fname == "fx":
            rec = _diff_fx(na, nb, base_verdict, ctx_a, ctx_b, cross, fx_reason)
            if rec:
                records.append(rec)
            continue
        if fname == "pal":
            rec = _diff_pal(na, nb, base_verdict, a, b, ctx_a, ctx_b, cross, same_effect, relevance)
            if rec:
                records.append(rec)
            continue
        if na == nb:
            continue
        if rule.gate is not None:  # dormant beats unresolvable/not-reported
            gated, why = _gate(rule.gate, fname, base_verdict, a, b, ctx_a, ctx_b, same_effect, relevance)
            if gated is Verdict.IGNORE:
                records.append(FieldDiff(fname, rule.category, gated, na, nb, why))
                continue
        verdict, reason = base_verdict, ""
        if isinstance(na, _Unresolvable) or isinstance(nb, _Unresolvable):
            u = na if isinstance(na, _Unresolvable) else nb
            records.append(FieldDiff(fname, rule.category, Verdict.UNRESOLVED, na, nb, u.why))
            continue
        if na is None or nb is None:
            missing = ctx_a.label if na is None else ctx_b.label
            if fname == "bm":
                # bm is only parsed/reported on 16.0+; absent == 0 (normal).
                other = nb if na is None else na
                if other in (None, 0):
                    continue
                records.append(FieldDiff(
                    fname, rule.category, Verdict.INFO, na, nb,
                    f"blend modes need WLED 16+; {missing} doesn't report bm (ignores it)",
                ))
                continue
            records.append(FieldDiff(fname, rule.category, Verdict.INFO, na, nb, f"not reported by {missing}"))
            continue
        if fname == "n":
            verdict, reason = _name_verdict(na, nb, base_verdict, kind, ctx_a, ctx_b)
            if verdict is None:
                continue
        elif rule.gate is not None:
            verdict, reason = _gate(rule.gate, fname, base_verdict, a, b, ctx_a, ctx_b, same_effect, relevance)
        elif fname == "of" and kind is DiffKind.LOOK and _length(a) != _length(b):
            verdict, reason = Verdict.INFO, "segment lengths differ, so offsets aren't comparable"
        elif fname == "bri" and kind is DiffKind.LOOK:
            reason = "segment bri is per-location tuning, not part of a look"
        elif rule.category is Category.GEOMETRY and kind is DiffKind.LIVE:
            reason = "geometry changed -- no longer the same segment"
        records.append(FieldDiff(fname, rule.category, verdict, na, nb, reason))

    return SegmentDiff(kind, tuple(records), ctx_a.label, ctx_b.label)


def _length(seg: Segment) -> Optional[int]:
    if isinstance(seg.start, int) and isinstance(seg.stop, int):
        return seg.stop - seg.start
    return seg.len


def _normalize(fname: str, v: Any, seg: Segment, ctx: DiffContext, kind: DiffKind,
               other: Segment, other_ctx: DiffContext) -> Any:
    if v is None:
        if fname == "n":
            return ""  # WLED omits n when unset (live), "" in presets
        return None
    if fname in ("fx", "pal", "sx", "ix", "bri") and isinstance(v, str):
        return _Unresolvable(v, "a step/random sentinel, resolved by firmware")
    if fname == "of":
        return _norm_offset(v, seg.start, seg.stop)
    if fname == "grp":
        return 1 if v == 0 else v
    if fname == "spc" and seg.grp == 0:
        return 0
    if fname == "stop" and isinstance(v, int) and ctx.led_count is not None:
        return min(v, ctx.led_count)
    if fname == "c3":
        return _clamp(v, 0, 31)
    if fname == "si":
        v16 = ctx.version is None or ctx.version >= (0, 15, 0)
        return _clamp(v, 0, 3 if v16 else 1)
    if fname == "cct" and isinstance(v, int) and v > 255:
        return (min(max(v, 1900), 10091) - 1900) >> 5  # setCCT(): kelvin -> 0-255
    if fname == "n" and isinstance(v, str):
        # the side that authored it gets truncated the way the OTHER side's
        # firmware would store it
        limit = other_ctx.name_max_len if kind is DiffKind.LAYOUT else None
        return v[:limit] if limit else v
    return v


def _name_verdict(na: str, nb: str, base: Verdict, kind: DiffKind,
                  ctx_a: DiffContext, ctx_b: DiffContext) -> tuple[Optional[Verdict], str]:
    if kind is DiffKind.LAYOUT:
        if nb == "":
            return base, (
                "name cleared on the device -- WLED clears n when start/stop "
                "change without a name (a geometry edit outside set_layout()); "
                "the next set_layout() rewrites it"
            )
        return base, "renamed on the device; the CFG name wins on the next set_layout()"
    if kind is DiffKind.LOOK:
        return base, "segment names are per-device labels"
    return base, "renamed"


def _same_effect(a: Segment, b: Segment, ctx_a: DiffContext, ctx_b: DiffContext,
                 cross: bool) -> tuple[Optional[bool], str]:
    """(same?, reason). same is None when it can't be established."""
    if a.fx is None or b.fx is None or isinstance(a.fx, str) or isinstance(b.fx, str):
        return None, "effect unknown on one side"
    if not cross:
        return a.fx == b.fx, ""
    na, nb = ctx_a.effect_name(a.fx), ctx_b.effect_name(b.fx)
    if na is None or nb is None:
        return None, "effect id has no name on " + (ctx_a.label if na is None else ctx_b.label)
    return na == nb, ""


def _diff_fx(na: Any, nb: Any, base: Verdict, ctx_a: DiffContext, ctx_b: DiffContext,
             cross: bool, fx_reason: str) -> Optional[FieldDiff]:
    if isinstance(na, _Unresolvable) or isinstance(nb, _Unresolvable):
        u = na if isinstance(na, _Unresolvable) else nb
        return FieldDiff("fx", Category.APPEARANCE, Verdict.UNRESOLVED, na, nb, u.why)
    if na is None or nb is None:
        if na == nb:
            return None
        return FieldDiff("fx", Category.APPEARANCE, Verdict.INFO, na, nb,
                         f"not reported by {ctx_a.label if na is None else ctx_b.label}")
    if not cross:
        if na == nb:
            return None
        ea, eb = ctx_a.effect_name(na), ctx_b.effect_name(nb)
        reason = f"{ea} -> {eb}" if ea and eb else ""
        return FieldDiff("fx", Category.APPEARANCE, base, na, nb, reason)
    ea, eb = ctx_a.effect_name(na), ctx_b.effect_name(nb)
    if ea is None or eb is None:
        return FieldDiff("fx", Category.APPEARANCE, Verdict.UNRESOLVED, na, nb,
                         fx_reason + " -- effect ids aren't portable across firmware versions")
    if ea == eb:
        return None  # same effect by name, whatever the ids
    return FieldDiff("fx", Category.APPEARANCE, base, na, nb, f"{ea!r} vs {eb!r} (compared by name)")


def _gate(gate: str, fname: str, base: Verdict, a: Segment, b: Segment,
          ctx_a: DiffContext, ctx_b: DiffContext, same_effect: Optional[bool],
          relevance: Optional[EffectRelevance]) -> tuple[Verdict, str]:
    if gate in ("param", "audio"):
        if same_effect is False:
            if relevance is None:
                used = False  # _changed_with_effect() reports unknown relevance itself
            elif gate == "param":
                used = fname in relevance.params
            else:
                used = relevance.audio is not False
            return _changed_with_effect(used, relevance)
        if relevance is None:
            return base, "effect metadata unavailable -- relevance unknown"
        if gate == "param":
            if fname in relevance.params:
                return base, "" if relevance.declared else "effect declares no metadata; UI shows this control"
            return Verdict.IGNORE, "the active effect doesn't use this parameter"
        if relevance.audio is None:
            return base, "effect declares no metadata -- audio relevance unknown"
        if relevance.audio:
            return base, ""
        return Verdict.IGNORE, "not an audio-reactive effect"
    if gate == "cct":
        cap = _cap_both(a, b, ctx_a, ctx_b, LC_CCT)
        if cap is False:
            return Verdict.IGNORE, "segment has no CCT capability (lc)"
        return base, "" if cap else "CCT capability unknown (no lc)"
    return base, ""


def _changed_with_effect(used_by_b: bool, relevance: Optional[EffectRelevance]) -> tuple[Verdict, str]:
    """Verdict for an effect-relative field when the effect itself changed:
    INFO if the effect now running on b uses it (or that's unknown),
    IGNORE if b's effect positively doesn't."""
    if relevance is None:
        return Verdict.INFO, "changed along with the effect (new effect's metadata unavailable)"
    if used_by_b:
        return Verdict.INFO, "changed along with the effect"
    return Verdict.IGNORE, "effect changed, and the new effect doesn't use this"


def _cap_both(a: Segment, b: Segment, ctx_a: DiffContext, ctx_b: DiffContext, bit: int) -> Optional[bool]:
    """Capability over the pair: False only if a known side says absent and
    no side says present; True if any side says present; else None."""
    caps = [ctx_a.capability(a, bit), ctx_b.capability(b, bit)]
    if any(c is True for c in caps):
        return True
    if any(c is False for c in caps):
        return False
    return None


def _diff_pal(na: Any, nb: Any, base: Verdict, a: Segment, b: Segment,
              ctx_a: DiffContext, ctx_b: DiffContext, cross: bool,
              same_effect: Optional[bool], relevance: Optional[EffectRelevance]) -> Optional[FieldDiff]:
    cat = Category.APPEARANCE
    if isinstance(na, _Unresolvable) or isinstance(nb, _Unresolvable):
        u = na if isinstance(na, _Unresolvable) else nb
        return FieldDiff("pal", cat, Verdict.UNRESOLVED, na, nb, u.why)
    if na is None or nb is None:
        if na == nb:
            return None
        return FieldDiff("pal", cat, Verdict.INFO, na, nb,
                         f"not reported by {ctx_a.label if na is None else ctx_b.label}")
    if not cross and na == nb:
        return None
    # relevance first: a dormant palette never matters, whatever its identity
    if _cap_both(a, b, ctx_a, ctx_b, LC_RGB) is False:
        if na == nb:
            return None
        return FieldDiff("pal", cat, Verdict.IGNORE, na, nb, "segment has no RGB (lc); WLED ignores pal")
    if same_effect is False:
        if na == nb:
            return None
        verdict, why = _changed_with_effect(relevance is not None and relevance.palette, relevance)
        return FieldDiff("pal", cat, verdict, na, nb, why)
    reason = ""
    if relevance is None:
        reason = "effect metadata unavailable -- palette relevance unknown"
    elif not relevance.palette:
        if na == nb:
            return None
        return FieldDiff("pal", cat, Verdict.IGNORE, na, nb, "the active effect doesn't use a palette")
    if not cross:
        return FieldDiff("pal", cat, base, na, nb, reason)
    return _diff_pal_cross(na, nb, base, ctx_a, ctx_b, reason)


def _diff_pal_cross(na: int, nb: int, base: Verdict, ctx_a: DiffContext,
                    ctx_b: DiffContext, reason: str) -> Optional[FieldDiff]:
    """Cross-device palette identity: built-ins by id (0-70 are identical
    across the fleet's firmware; 71 is 16-only); custom/usermod palettes
    have no cross-device identity until item 8 supplies one via
    ``DiffContext.palette_identity``."""
    cat = Category.APPEARANCE
    ka, kb = ctx_a.palette_kind(na), ctx_b.palette_kind(nb)
    mutable = ("custom", "usermod")
    if ka == "builtin" and kb == "builtin":
        return None if na == nb else FieldDiff("pal", cat, base, na, nb, reason)
    if ka is None or kb is None:  # classification unknown on a side
        if na == nb:
            return None
        return FieldDiff("pal", cat, base, na, nb, reason or "palette classification unknown on one side")
    if ka == "builtin" or kb == "builtin":  # one built-in, one custom
        if na == nb:
            not_builtin = ctx_a.label if ka != "builtin" else ctx_b.label
            return FieldDiff("pal", cat, Verdict.UNRESOLVED, na, nb,
                             f"palette {na} is built-in on one side but not on {not_builtin} (e.g. 71 is 16.0+ only)")
        return FieldDiff("pal", cat, base, na, nb, "built-in vs custom palette")
    assert ka in mutable and kb in mutable
    if ctx_a.palette_identity is not None and ctx_b.palette_identity is not None:
        ia, ib = ctx_a.palette_identity(na), ctx_b.palette_identity(nb)
        if ia is not None and ib is not None:
            if ia == ib:
                return None
            return FieldDiff("pal", cat, base, na, nb, "custom palettes differ by content identity")
    return FieldDiff("pal", cat, Verdict.UNRESOLVED, na, nb,
                     "custom palette identity across devices is unresolved (roadmap item 8)")


def _diff_colors(a: Segment, b: Segment, base: Verdict, ctx_a: DiffContext, ctx_b: DiffContext,
                 same_effect: Optional[bool], relevance: Optional[EffectRelevance]) -> list[FieldDiff]:
    ca, cb = a.col, b.col
    if ca is None and cb is None:
        return []
    out: list[FieldDiff] = []
    cap = _cap_both(a, b, ctx_a, ctx_b, LC_RGB | LC_WHITE)
    for i in range(3):
        va = _norm_color_slot(ca[i]) if isinstance(ca, (list, tuple)) and i < len(ca) else None
        vb = _norm_color_slot(cb[i]) if isinstance(cb, (list, tuple)) and i < len(cb) else None
        if _colors_equal(va, vb):
            continue
        fname = f"col[{i}]"
        verdict, why = _color_slot_gate(i, base, cap, same_effect, relevance)
        if verdict is Verdict.IGNORE:  # dormant beats unresolvable/not-reported
            out.append(FieldDiff(fname, Category.APPEARANCE, verdict, va, vb, why))
            continue
        if isinstance(va, _Unresolvable) or isinstance(vb, _Unresolvable):
            u = va if isinstance(va, _Unresolvable) else vb
            out.append(FieldDiff(fname, Category.APPEARANCE, Verdict.UNRESOLVED, va, vb, u.why))
            continue
        if va is None or vb is None:
            if ca is None or cb is None:
                missing = ctx_a.label if ca is None else ctx_b.label
                verdict, why = Verdict.INFO, f"not reported by {missing}"
            else:
                why = "slot missing on one side"
        out.append(FieldDiff(fname, Category.APPEARANCE, verdict, va, vb, why))
    return out


def _color_slot_gate(i: int, base: Verdict, cap: Optional[bool], same_effect: Optional[bool],
                     relevance: Optional[EffectRelevance]) -> tuple[Verdict, str]:
    if cap is False:
        return Verdict.IGNORE, "segment has neither RGB nor white (lc); WLED ignores col"
    if same_effect is False:
        return _changed_with_effect(relevance is not None and i in relevance.colors, relevance)
    if relevance is None:
        return base, "effect metadata unavailable -- slot relevance unknown"
    if i not in relevance.colors:
        return Verdict.IGNORE, "the active effect doesn't use this colour slot"
    return base, "" if relevance.declared else "effect declares no metadata; UI shows this slot"


# --- state-level ---------------------------------------------------------------


@dataclass(frozen=True)
class StateDiff:
    """A whole-state comparison: state-level look fields, plus one
    ``SegmentDiff`` per segment id present on both sides, plus ids only on
    one side (``added`` = only on b, ``removed`` = only on a)."""

    kind: DiffKind
    state: tuple[FieldDiff, ...]
    segments: dict[int, SegmentDiff]
    added: tuple[int, ...]
    removed: tuple[int, ...]
    label_a: str = "a"
    label_b: str = "b"

    @property
    def equal(self) -> bool:
        return (
            not self.added
            and not self.removed
            and not any(_counts(r) for r in self.state)
            and all(d.equal for d in self.segments.values())
        )

    @property
    def worst(self) -> Optional[Verdict]:
        records = list(self.state) + [r for d in self.segments.values() for r in d.records]
        w = _worst(records)
        if (self.added or self.removed) and (w is None or w.severity < Verdict.DRIFT.severity):
            return Verdict.DRIFT
        return w

    def summary(self, include_ignored: bool = False, names: Optional[Mapping[int, str]] = None) -> str:
        lines = [f"{self.label_a} -> {self.label_b} ({self.kind.value})"]
        for r in self.state:
            if include_ignored or r.verdict is not Verdict.IGNORE:
                lines.append(f"  state.{r}")
        for sid, d in sorted(self.segments.items()):
            rows = d.records if include_ignored else d.significant
            if rows:
                label = f"seg {sid}" + (f" ({names[sid]})" if names and sid in names else "")
                lines.append(f"  {label}:")
                lines.extend(f"    {r}" for r in rows)
        if self.added:
            lines.append(f"  segments only on {self.label_b}: {list(self.added)}")
        if self.removed:
            lines.append(f"  segments only on {self.label_a}: {list(self.removed)}")
        if len(lines) == 1:
            lines.append("  (no differences)")
        return "\n".join(lines)


def diff_states(
    a: Union[State, dict],
    b: Union[State, dict],
    kind: DiffKind = DiffKind.LIVE,
    ctx_a: Optional[DiffContext] = None,
    ctx_b: Optional[DiffContext] = None,
) -> StateDiff:
    """Compare two whole states (``State`` objects or ``todict()``-shaped
    dicts, e.g. a ``Device.snapshot()`` or ``state_history`` entry).
    Segments are paired by id."""
    a = a if isinstance(a, State) else State.from_json(dict(a))
    b = b if isinstance(b, State) else State.from_json(dict(b))
    ctx_a = ctx_a or DiffContext(label="a")
    ctx_b = ctx_b or ctx_a
    state_records: list[FieldDiff] = []
    for fname, verdicts in STATE_RULES.items():
        verdict = verdicts.get(kind)
        if verdict is None:
            continue
        va, vb = getattr(a, fname), getattr(b, fname)
        if va == vb:
            continue
        if va is None or vb is None:
            missing = ctx_a.label if va is None else ctx_b.label
            state_records.append(FieldDiff(fname, Category.STATE, Verdict.INFO, va, vb, f"not reported by {missing}"))
            continue
        state_records.append(FieldDiff(fname, Category.STATE, verdict, va, vb))
    segs_a = {s.id: s for s in (a.seg or [])}
    segs_b = {s.id: s for s in (b.seg or [])}
    segments = {
        sid: diff_segments(segs_a[sid], segs_b[sid], kind, ctx_a, ctx_b)
        for sid in sorted(segs_a.keys() & segs_b.keys())
    }
    return StateDiff(
        kind,
        tuple(state_records),
        segments,
        added=tuple(sorted(segs_b.keys() - segs_a.keys())),
        removed=tuple(sorted(segs_a.keys() - segs_b.keys())),
        label_a=ctx_a.label,
        label_b=ctx_b.label,
    )


# --- layout drift (Installation.layout_drift()'s report) ------------------------


@dataclass
class LayoutDriftReport:
    """Does one controller's live segment array still match its layout,
    and has the CFG changed since that layout was applied? Built by
    ``Installation.layout_drift()``; read-only (nothing is pushed, and the
    local model isn't touched).

    ``source`` -- which layout was picked: ``"active"`` (applied through
    ``set_layout()`` this session), ``"stored"`` (the last applied layout
    recorded in ``device_state.json``, from any session), ``"explicit"``
    (caller named it), ``"inferred"`` (nothing known -- every registered
    layout was tried and the best geometry match picked), ``"unmatched"``
    (tried, none matches the live geometry), or ``"none"`` (no layouts).

    ``reference`` -- what the live segments were compared against:
    ``"applied"`` (the structure last pushed for this layout -- so
    ``segments``/``missing``/``extra`` are pure *device drift*) or
    ``"cfg"`` (the current CFG layout, when nothing was recorded as
    applied for it). ``segments`` pairs each reference entry with the live
    segment at its id, keyed by name.

    ``cfg_changes``/``cfg_added``/``cfg_removed`` -- only with
    ``reference="applied"``: how the current CFG layout differs from what
    was applied (applied -> CFG, per entry name; entry ids added to or
    removed from the layout since). ``layout_in_cfg`` is ``False`` when the
    applied layout has since been renamed or removed from the CFG.

    ``matches`` -- no device drift and no CFG edit since applied, i.e. the
    live segments are what the current CFG layout describes (a
    ``set_layout()`` would change nothing structural). ``INFO`` rows never
    count (see ``SegmentDiff.equal``).
    """

    ctrl_name: str
    layout_name: Optional[str]
    source: str
    segments: dict[str, SegmentDiff] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    extra: list[Segment] = field(default_factory=list)
    candidates: list[tuple[str, int, int]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: Optional[BaseException] = None
    reference: str = "cfg"
    applied_at: Optional[str] = None
    cfg_changes: dict[str, tuple[FieldDiff, ...]] = field(default_factory=dict)
    cfg_added: list[str] = field(default_factory=list)
    cfg_removed: list[str] = field(default_factory=list)
    layout_in_cfg: bool = True

    @property
    def device_drift(self) -> bool:
        """Live segments differ from the reference (see ``reference``)."""
        return bool(self.missing or self.extra or any(not d.equal for d in self.segments.values()))

    @property
    def cfg_edited(self) -> bool:
        """The CFG layout changed (or disappeared) since it was applied."""
        return bool(self.cfg_changes or self.cfg_added or self.cfg_removed or not self.layout_in_cfg)

    @property
    def matches(self) -> bool:
        return (
            self.error is None
            and self.layout_name is not None
            and not self.device_drift
            and not self.cfg_edited
        )

    @property
    def drift(self) -> list[tuple[str, FieldDiff]]:
        return [(n, r) for n, d in self.segments.items() for r in d.significant]

    def _status(self) -> str:
        if self.matches:
            return "matches"
        if not self.cfg_edited:
            return "DRIFT"
        edit = "layout no longer in the CFG" if not self.layout_in_cfg else "CFG edited since applied"
        if self.device_drift:
            return f"DRIFT, and {edit}"
        return f"matches what was applied; {edit}"

    def summary(self) -> str:
        head = f"{self.ctrl_name}: "
        if self.error is not None:
            return head + f"could not fetch live state ({type(self.error).__name__}: {self.error})"
        if self.layout_name is None:
            head += {"none": "no layouts registered", "unmatched": "live geometry matches no registered layout"}.get(
                self.source, "no layout"
            )
        else:
            head += f"layout {self.layout_name!r} ({self.source}) -- " + self._status()
        lines = [head]
        lines.extend(f"  note: {n}" for n in self.notes)
        vs = "applied" if self.reference == "applied" else "CFG"
        for name, d in self.segments.items():
            if d.significant:
                lines.append(f"  {name}:")
                lines.extend(f"    {r}" for r in d.significant)
        if self.missing:
            lines.append(f"  missing on device (no live segment at their id; {vs} layout): {self.missing}")
        if self.extra:
            lines.append(
                "  extra live segments (not in the layout; set_layout() would delete them): "
                + ", ".join(f"id {s.id} [{s.start}-{s.stop})" + (f" {s.n!r}" if s.n else "") for s in self.extra)
            )
        if self.cfg_changes or self.cfg_added or self.cfg_removed:
            lines.append("  CFG edits since applied (applied -> CFG; the next set_layout() sends these):")
            for name, recs in self.cfg_changes.items():
                lines.append(f"    {name}: " + "; ".join(f"{r.field} {r.a!r} -> {r.b!r}" for r in recs))
            if self.cfg_added:
                lines.append(f"    added to the layout: {self.cfg_added}")
            if self.cfg_removed:
                lines.append(f"    removed from the layout: {self.cfg_removed}")
        if self.candidates and self.source in ("inferred", "unmatched"):
            lines.append(
                "  candidates (layout, geometry mismatches, other differences): "
                + ", ".join(f"{n} ({g}, {o})" for n, g, o in self.candidates)
            )
        return "\n".join(lines)


def _entry_field_order(keys: Iterable[str]) -> list[str]:
    order = ["id"] + list(FIELD_RULES)
    return sorted(keys, key=lambda k: (order.index(k) if k in order else len(order), k))


def layout_entries_changes(
    applied: Iterable[Mapping[str, Any]],
    entries: list,
) -> tuple[dict[str, tuple[FieldDiff, ...]], list[str], list[str]]:
    """What the next ``set_layout()`` would send differently from the last
    push: ``applied`` is the pushed structure (``{"id": ..., **
    layout_command_fields()}`` per entry, as recorded in
    ``device_state.json``), ``entries`` the current CFG layout
    (``(name, Segment[, tags])``). Both sides are exactly what
    ``set_layout()`` sends, so this is plain equality per field -- no
    firmware normalization involved (that's the live side's business).

    Paired by segment id, like ``compare_layout()``. Returns ``(changes by
    CFG entry name -- one DRIFT FieldDiff per changed field, a = applied,
    b = CFG; entry names only in the CFG; entry names only in the applied
    layout)``. A renamed entry shows up as an ``n`` change.
    """
    applied_by_id = {e["id"]: dict(e) for e in applied}
    cfg_by_id: dict[int, dict] = {}
    for entry in entries:
        name, seg = entry[0], entry[1]
        cfg_by_id[seg.id] = {"id": seg.id, **layout_command_fields(name, seg)}
    changes: dict[str, tuple[FieldDiff, ...]] = {}
    for sid in sorted(applied_by_id.keys() & cfg_by_id.keys()):
        a, b = applied_by_id[sid], cfg_by_id[sid]
        records = []
        for k in _entry_field_order(a.keys() | b.keys()):
            if a.get(k) != b.get(k):
                rule = FIELD_RULES.get(k)
                category = rule.category if rule is not None else Category.STRUCTURAL
                records.append(FieldDiff(k, category, Verdict.DRIFT, a.get(k), b.get(k), "CFG edited since applied"))
        if records:
            changes[b["n"]] = tuple(records)
    added = [cfg_by_id[i]["n"] for i in sorted(cfg_by_id.keys() - applied_by_id.keys())]
    removed = [applied_by_id[i].get("n") or f"id {i}" for i in sorted(applied_by_id.keys() - cfg_by_id.keys())]
    return changes, added, removed


def compare_layout(
    entries: list,
    live: list[Segment],
    ctx: Optional[DiffContext] = None,
) -> tuple[dict[str, SegmentDiff], list[str], list[Segment]]:
    """Pair a layout's entries (``(name, Segment[, tags])``) with live
    segments by id and ``LAYOUT``-diff each pair. Returns ``(diffs by CFG
    name, entry names with no live segment at their id, live segments
    whose id isn't in the layout)``."""
    live_by_id = {s.id: s for s in live}
    diffs: dict[str, SegmentDiff] = {}
    missing: list[str] = []
    layout_ids = set()
    for entry in entries:
        name, seg = entry[0], entry[1]
        layout_ids.add(seg.id)
        target = live_by_id.get(seg.id)
        if target is None:
            missing.append(name)
            continue
        diffs[name] = diff_segments(seg, target, DiffKind.LAYOUT, ctx, name=name)
    extra = [s for s in live if s.id not in layout_ids]
    return diffs, missing, extra


def geometry_mismatches(diffs: Mapping[str, SegmentDiff], missing: list, extra: list) -> int:
    return (
        len(missing)
        + len(extra)
        + sum(1 for d in diffs.values() for r in d.records if r.category is Category.GEOMETRY)
    )
