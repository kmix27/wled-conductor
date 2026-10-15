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

Effects are numbered, and the numbers can differ between firmware
versions, so look them up by name on a controller:

```python
--8<-- "docs/examples/guides.py:effects"
```

| Shorthand | Same as | Sets |
|---|---|---|
| `eff(id, ...)` | `seg(fx=id, ...)` | the effect |
| `speed(n, ...)` | `seg(sx=n, ...)` | effect speed, 0–255 |
| `pal(id, ...)` | `seg(pal=id, ...)` | the palette |

Everything else an effect takes is a `seg()` keyword: `ix` (intensity),
`c1`–`c3` (custom sliders), `o1`–`o3` (options). Palette names are in
`inst.p0.palette_names`. For custom palettes shared across controllers,
see [Presets and palettes](presets-palettes.md#share-a-custom-palette).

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
  controller-wide fields: `transition` (in tenths of a second), `on`,
  `ps` (load a preset), and more.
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
