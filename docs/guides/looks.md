# Building looks

A look is a set of segment settings: colors, an effect and its
parameters, a palette, brightness, and motion offsets. Everything on
this page queues changes; nothing reaches the controllers until
`sync()`, and the whole chain goes out as one request per controller.

## Colors

Each WLED segment has three color slots. What they mean depends on the
effect; typically slot 0 is the main color and slot 1 the background.
`col` sets slots in order, and each color can be a
[`Colors`][wled_conductor.named_colors.Colors] member, a hex string, a
[`Color`][wled_conductor.colors.Color], or an `[r, g, b]` list:

```python
--8<-- "docs/examples/guides.py:colors"
```

[`primary()`][wled_conductor.installation.Installation.primary],
[`secondary()`][wled_conductor.installation.Installation.secondary] and
[`tertiary()`][wled_conductor.installation.Installation.tertiary] set one
slot and keep the others, which is what you want when changing a
background without retyping the main color.

`Colors` has the five pure primaries (`RED`, `GREEN`, `BLUE`, `BLACK`,
`WHITE`) and the ~950 names from the xkcd color survey, in PascalCase.
Find one by searching, or preview them in a notebook:

```python
--8<-- "docs/examples/guides.py:find_colors"
```

`Colors.Amber.show()` displays a swatch, and `Colors.show_grid()` shows
every color grouped by hue.

## Effects and palettes

Every WLED effect is a class, with one keyword per control the effect
shows in WLED's UI. `inst.fx` offers the ones your controllers report,
and your editor knows each one's signature. Calling one makes an
effect value; queue it with `eff()`, or pass it to `seg()` as `fx`
along with other fields:

```python
--8<-- "docs/examples/guides.py:effects"
```

A value names the effect, not its id. WLED numbers effects differently
between firmware versions, so each controller resolves the value to its
own id and parameter slots when it's queued. If a matched controller
doesn't have the effect, or a parameter you set, the call raises and
nothing is queued.

- **Effect names** are PascalCase: `"Fireworks 1D"` is `Fireworks1D`,
  `"Sparkle+"` is `SparklePlus`. `inst.fx["Sparkle+"]` looks one up by
  its WLED name, and tab completion lists the ones you have.
- **Parameter names** come from the control's label: `speed`,
  `intensity`, `duty_cycle`, `num_dots` (`"# of dots"`). The
  [effect reference](../api/effect_defs.md) lists every effect's
  parameters with their ranges and defaults, as does
  `help(inst.fx.Blink)`.
- **Parameters you leave out stay as they are** on each segment.
  `inst.fx.Blink.defaults(speed=200)` has each controller set every
  other effect control, including hidden ones an effect still reads,
  to the value its firmware loads when you pick the effect in WLED's
  UI, so the look doesn't depend on what ran before.
  `defaults(with_palette=True)` also loads the effect's own palette,
  where it has one; see
  [Palettes and effects](../concepts/palettes-presets.md#palettes-and-effects).
- **Firmware differences are handled per controller.** The classes
  cover WLED 0.14.0 to 16.0.1. A parameter only some releases have says
  which in its description; a control WLED relabelled keeps one name
  and resolves on either release. See
  [Effects across firmware](../concepts/palettes-presets.md#effects-across-firmware).
- **One controller:** `inst.p0.fx` offers that controller's effects,
  with its ids (`inst.p0.fx[9]`) and parameters
  (`inst.p0.fx.params_of(inst.fx.Scanner)`), and
  `inst.p0.fx.from_segment(seg)` reads a segment's running effect back
  as a value.

Palettes work the same way. `inst.palettes` offers every palette your
controllers report, and a palette value goes to `pal()`, or to `seg()`
as `pal`:

```python
--8<-- "docs/examples/guides.py:palettes"
```

- **Palette names** follow the effects' rule, with `&` read as `And`:
  `"Red & Blue"` is `RedAndBlue`, and `inst.palettes["Red & Blue"]`
  looks one up by its WLED name. The
  [palette reference](../api/palette_defs.md) lists every built-in.
- **Custom palettes** you share with
  [`push_palette()`][wled_conductor.installation.Installation.push_palette]
  go by the name you push them under (`inst.palettes.DuskSky`); others
  are `Custom0`, `Custom1`, ... by slot. Their ids differ between
  firmware versions, and each controller resolves the value to its own;
  see [Presets and palettes](presets-palettes.md#share-a-custom-palette).
- **One controller:** `inst.p0.palettes` has that controller's ids
  (`inst.p0.palettes[16]`, `id_of(...)`) and gradient stops
  (`gradient(...)`), and suggests palettes that blend into each other
  across adjacent segments (`nearest(...)`).
- **Previews:** `inst.palettes.show()` draws every palette as a color
  strip in a notebook (or the terminal), with its id, name and kind;
  name some to see just those, or filter with `kind=`. Across
  controllers, it doubles as a sync report; see
  [Presets and palettes](presets-palettes.md#check-which-palettes-are-shared).
  `inst.p0.palettes.show()` covers one controller, and a gradient has
  its own: `inst.p0.palettes.gradient(inst.palettes.Lava).show()`.

| Shorthand | Same as | Sets |
|---|---|---|
| `eff(effect, ...)` | `seg(fx=effect, ...)` | the effect and its parameters |
| `speed(n, ...)` | `seg(sx=n, ...)` | effect speed alone, 0–255 |
| `pal(palette, ...)` | `seg(pal=palette, ...)` | the palette |

`seg(fx=...)` and `seg(pal=...)` also take a plain id, and the slot
keys (`sx`, `ix`, `c1`–`c3`, `o1`–`o3`) work as `seg()` keywords on
their own.

## Motion across segments

An effect normally starts at the same point in every segment, so eight
beams running a scrolling effect show the same pattern side by side.
[`offsets()`][wled_conductor.installation.Installation.offsets] rotates
each matched segment's pixels by a different amount, so the pattern
travels from one segment to the next:

```python
--8<-- "docs/examples/guides.py:offsets"
```

| Mode | Offsets |
|---|---|
| `"stagger"` | climb with segment id, restarting on each controller |
| `"reverse_stagger"` | the same, climbing the other way |
| `"global_stagger"` | climb once across every controller, end to end |
| `"global_reverse_stagger"` | the same, the other way |
| `"random"` | independent random offset per segment |
| `"default"` | every offset back to 0 |

Each offset is computed from the segment's own length, so strings don't
need to be the same size.

Offsets only show with effects that draw a pattern along the segment,
such as Glitter scrolling a palette, Rainbow scrolling the color wheel,
or a chase. An effect
that lights every pixel alike, such as Breathe or Solid with one color,
looks the same however its pixels are rotated.

!!! note "Offsets and layouts"
    Offsets set here belong to the look:
    [`layout_drift()`](../concepts/drift.md) lists them but doesn't count
    them as drift. Applying a layout resets every offset to 0, or to the
    entry's own `of` if it sets one, so set offsets after
    `set_layout()` in the chain. A layout entry with a nonzero `of` owns
    that offset, and a different live value is drift.

## Brightness and transitions

```python
--8<-- "docs/examples/guides.py:brightness"
```

- [`bri()`][wled_conductor.installation.Installation.bri] sets each
  controller's master brightness. Segment `bri` scales within it.
- [`state()`][wled_conductor.installation.Installation.state] sets
  controller-wide fields: `transition` (in tenths of a second, so
  `transition=5 * 10` is a 5-second crossfade), `on`, `ps` (load a
  preset), and more.
- [`on()`][wled_conductor.installation.Installation.on] /
  [`off()`][wled_conductor.installation.Installation.off] queue power;
  `on_sync()` / `off_sync()` push it immediately.

## Try before you keep

```python
--8<-- "docs/examples/guides.py:demo_sync"
```

[`demo_sync()`][wled_conductor.installation.Installation.demo_sync]
reverts even if you interrupt it. To step back after an ordinary
`sync()`, use [`revert()`](operations.md#undo).

## Putting it together

The look from the home page, end to end: a rainbow wave rolling along the
beams of both controllers, and brighter posts by the street, saved as a
preset and recalled:

```python
--8<-- "docs/examples/guides.py:home"
```

## Related

- [Addressing segments](addressing.md)
- [Presets and palettes](presets-palettes.md): keeping a look
- [Queue, sync and history](../concepts/sync.md)
- API: [`Installation.seg()`][wled_conductor.installation.Installation.seg],
  [`Segment`][wled_conductor.models.Segment] (every field, with ranges)
