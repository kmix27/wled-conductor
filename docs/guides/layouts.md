# Working with layouts

A [layout](../concepts/layouts.md) is a named way of slicing a
controller's pixels into segments. Switching layouts changes *where*
segments are; it never changes what they look like.

## Switch layouts

```python
--8<-- "docs/examples/guides.py:switch"
```

Stage the layout first and the look after it in the same chain.
`set_layout()` replaces the segments, so changes queued before it are
discarded. The whole chain still goes out as one request per controller.

When a switch splits a segment, the new pieces inherit the look of the
segment they came from, so a running effect carries over. Pass
`inherit_appearance=False` to leave new segments on WLED's default.

## Overlays

Overlay layouts put a second segment over the same pixels, blended on
top with a blend mode (`bm`, WLED 16.0+). Use them to layer one effect
over another, such as a scanner sweeping over steady colors:

```python
--8<-- "docs/examples/guides.py:overlays"
```

The three generated overlay layouts differ in what the overlays cover:

| Layout | Primaries | Overlays |
|---|---|---|
| `string_overlay` | whole strings | one per string |
| `boundary_string_overlay` | each part | one per string, across its parts (`p0_s0_overlay`) |
| `boundary_overlay` | each part | one per part (`p0_s0_beam_overlay`) |

Select overlays with the `overlay` tag and primaries with `primary`.
Names alone are ambiguous, because `seg_kwd="beam"` matches
`p0_s0_beam_overlay` too.

## Author a custom layout

The generated layouts cover the common slicings. For anything else,
such as a segment running across two strings or a part split where you
never marked a boundary, declare segments one at a time with a
[`LayoutPlan`][wled_conductor.layout_plan.LayoutPlan]:

```python
--8<-- "docs/examples/guides.py:plan"
```

Each segment spans `start` to `end`, where each point is:

- **a recorded label on a string:** `(string, "label")`, like
  `(0, "beam_start")`. Strings are numbered in the order they're
  configured in WLED. A bare label with `bus=` also works.
- **a literal pixel index** on the controller: `400`. No boundary data
  needed, which is handy for a part you measured with a tape measure.

!!! warning "`end` is exclusive"
    Like WLED's own `stop`, the end pixel isn't included. A label marks a
    specific pixel, so `end=(0, "post_end")` stops *before* the post's
    last pixel. End a span at the **next** part's `_start` label, the
    next string's `bus_start`, or a literal index one past the last
    pixel, as the example does.

`overlay=True` adds an overlay twin, tagged `overlay`, with `overlay_bm`
as its blend mode. Any other `Segment` field (`rev`, `mi`, `grp`, `spc`,
`of`, `bm`) can be passed and is sent as part of the layout. Each
segment is tagged from its name, like generated ones.

[`materialize()`][wled_conductor.layout_plan.LayoutPlan.materialize]
adds the layout to the config and makes it available to `set_layout()`;
`save_cfg()` writes it to the file.

## Different layouts per controller

`set_layout(name, ctrl_name)` stages a layout on one controller and
leaves the others alone. Chain several to switch them together:

```python
--8<-- "docs/examples/guides.py:mixed"
```

Without `ctrl_name`, `set_layout()` applies to every controller that
has a layout by that name and skips the rest, so a layout that exists on
only some controllers is safe to apply installation-wide.

## Regenerate after re-marking

If you mark new boundaries, regenerate. Existing layouts are protected
unless you ask:

```python
await inst.generate_layouts(overlay_bm=1, overwrite=True)
inst.save_cfg()
```

`patterns=["boundary"]` limits it to some patterns, and `ctrl_name` to
one controller.

## Related

- [Layouts and boundaries](../concepts/layouts.md): what a layout sends,
  and why
- [Drift](../concepts/drift.md): checking a layout is still in place
- API: [`set_layout()`][wled_conductor.installation.Installation.set_layout],
  [`generate_layouts()`][wled_conductor.installation.Installation.generate_layouts],
  [`layout_plan()`][wled_conductor.installation.Installation.layout_plan]
