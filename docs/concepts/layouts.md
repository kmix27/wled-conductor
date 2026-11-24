# Layouts and boundaries

WLED gives every controller one flat strip of pixels, numbered from 0,
and lets you carve it into **segments**, each running its own effect.
wled-conductor adds two ideas on top: **boundaries**, which record where
the physical parts of your installation are, and **layouts**, which are
named plans for carving those parts into segments.

## Three ways to look at the same pixels

```mermaid
flowchart LR
    subgraph physical ["Buses (physical, set up in WLED)"]
        b0["pin 16: pixels 0-99"]
        b1["pin 17: pixels 100-199"]
    end
    subgraph marks ["Boundaries (recorded once)"]
        m0["post_end @ 39<br/>beam_start @ 40"]
    end
    subgraph layouts ["Layouts (named segment plans)"]
        l1["string<br/>p0_s0_string 0-99<br/>p0_s1_string 100-199"]
        l2["boundary<br/>p0_s0_post 0-39, p0_s0_beam 40-99<br/>p0_s1_post 100-139, ..."]
    end
    physical --> marks --> layouts
```

**Buses** are the controller's physical LED outputs: one per string,
configured in WLED's LED preferences. wled-conductor reads them
(`await inst.p0.fetch_buses()`) but never changes them. A controller's
buses sit end to end in one global pixel index, which is why a segment
can span two strings.

**Boundaries** are labeled pixel positions on a bus, such as "the post
ends at pixel 39 of this string". Each is stored with both its
bus-local index and its global index, against the physical bus it's on.
You find them once on the real hardware (see
[Getting started](../getting-started.md#3-find-the-boundaries)) and they
stay valid however you later slice the strip.

**Layouts** are named lists of segments for one controller: each entry
is a name, a [`Segment`][wled_conductor.models.Segment] with its geometry,
and a set of tags. A controller can have any number of layouts, and
[`set_layout()`][wled_conductor.installation.Installation.set_layout]
switches between them.

## From boundaries to regions

Label boundaries `<part>_start` and `<part>_end`. Each marker belongs
to one side of the cut it makes: a `_start` pixel is the first pixel of
the region after it, an `_end` pixel the last pixel of the region before
it. The cuts split the bus into regions that never overlap, and each
region is named after its own markers, the `_start` that opens it and
the `_end` that closes it:

| Markers on one 100-LED string | Regions generated |
|---|---|
| `post_end` 39, `beam_start` 40 | `post` 0–39, `beam` 40–99 |
| `post_end` 39, `beam_start` 40, `beam_end` 79, `cap_start` 80 | `post` 0–39, `beam` 40–79, `cap` 80–99 |
| `post_end` 39 | `post` 0–39, `unnamed` 40–99 |
| `post_end` 39, `beam_end` 79 | `post` 0–39, `beam` 40–79, `unnamed` 80–99 |
| (none) | `unnamed` 0–99 |

The bus's own first and last pixel bound the outer regions, so
`post_end` alone names everything up to it. An `_end` and the next
part's `_start` on neighboring pixels, like 39 and 40, make one cut, so
nothing lies between them. The same regions, independent of any layout,
are the [runs](../guides/live-view.md#runs-the-pieces-a-view-is-drawn-from)
a live view is drawn from. A label that doesn't end in `_start` or `_end`
is skipped with a warning.

!!! warning "Mark both sides of every seam"
    Record the last pixel of one part (`post_end`) *and* the first pixel
    of the next (`beam_start`). The pixels past a lone marker belong to no
    part, so they're `unnamed`, with a warning that says which index to
    mark. A region opened by one part's `_start` and closed by another's
    `_end` is named `<a>_to_<b>`, also with a warning. When a
    name repeats on one string, the later regions get `_2`, `_3`, ...
    Segment names are `<controller>_s<string>_<region>`, with **strings numbered in the order they're configured in WLED, not by GPIO pin.**

## Where layouts come from

Generated
:   [`generate_layouts()`][wled_conductor.installation.Installation.generate_layouts]
    builds five standard patterns from boundaries: whole strings, every
    region, and three overlay variants. Use them as-is or as a starting
    point.

Planned
:   A [`LayoutPlan`][wled_conductor.layout_plan.LayoutPlan] declares
    segments one at a time between any two points (a recorded label or a
    literal pixel index), merging or skipping boundaries as the design
    needs. See [Author a custom layout](../guides/layouts.md#author-a-custom-layout).

Written by hand
:   A layout is just a list of entries in the
    [config file](data.md#the-installation-config), so you can write or
    edit one directly.

All three end up in the same place: the controller's `named_segments`
in the installation config.

## Layouts are structure, never appearance

A layout decides *where* segments are, not what they look like. When a
layout is applied, each segment is sent with:

- its geometry (`start`, `stop`, and the 2D fields when set),
- its name (`n`), so the WLED app shows it too,
- every **structural** field: `rev`, `mi`, `grp`, `spc`, `of` and `bm`,
  using the entry's value or WLED's own default.

Appearance fields (color, effect, palette, brightness) on a layout entry
are ignored with a warning. Looks are applied separately, with
[`seg()`][wled_conductor.installation.Installation.seg] and friends or a
preset.

This split is deliberate. WLED keeps a segment's grouping, spacing and
offset when its range changes, so without resending the structural
fields, a grouping left over from last week's look would silently apply
to this week's layout. Resending them makes every switch land in the
same known state.

## Switching layouts

`set_layout()` stages the new segments locally. At the next `sync()`,
each controller receives the full layout plus a delete for every segment
id above the layout's count, up to the controller's segment limit. WLED
ignores deletes for ids that don't exist, so this is safe whatever is
live. No live read is needed first. The cost is that re-applying the
same layout always resends its geometry.

What keeps running across a switch:

- A segment id that existed before keeps its running effect over its
  new range.
- A brand-new id **inherits the look of the old segment it covers**, so
  splitting a running string doesn't leave the new pieces on WLED's
  default solid orange. Pass `inherit_appearance=False` to skip this.

If one controller's push fails, only that controller rolls back; the
others keep the new layout. See [Queue, sync and history](sync.md).

## Overlays

An overlay is a segment that covers the same pixels as another one and
blends on top of it. WLED draws segments in ascending id order, so a
higher id composites over a lower one, using the top segment's blend
mode (`bm`, WLED 16.0+). The generated overlay layouts give each overlay
the id right after what it covers, and tag's primaries (those running the main effect) `primary` and overlays (the blended effect) `overlay`.

Overlay names extend their primary's name (`p0_s0_beam_overlay`), so
`seg_kwd="beam"` matches both. Use tags to tell them apart:

```python
inst.seg(seg_kwd="beam", seg_tags=["overlay"], fx=sparkle)   # overlays only
inst.seg(where_tags="beam & !overlay", fx=breathe)           # primaries only
```

## Limits

Every controller has a maximum segment count, which the firmware
reports as `info.leds.maxseg` (typically 16 on ESP8266 and 32 or more on
ESP32). A layout with more entries than that is kept
in the config but not registered for `set_layout()`, with a warning.
`generate_layouts()` skips patterns that don't fit; the densest one,
`boundary_overlay`, is the usual casualty. A custom [`LayoutPlan`][wled_conductor.layout_plan.LayoutPlan] must also keep this ceiling in mind. 

## Which layout is a controller on?

Each [`Device`][wled_conductor.device.Device] tracks this twice:

- `active_layout`: what names resolve against right now. It's set as
  soon as you stage a layout, and rolled back if the push fails.
- `applied_layout`: what was last confirmed pushed, with the exact
  segments sent. It's recorded on disk, so the next session knows it
  too, and it's what [drift checks](drift.md) compare against.

## Related

- [Getting started, steps 3–5](../getting-started.md#3-find-the-boundaries)
- [Working with layouts](../guides/layouts.md)
- [Selecting segments](selectors.md), including how tags come from names
- API: [`set_layout()`][wled_conductor.installation.Installation.set_layout],
  [`generate_layouts()`][wled_conductor.installation.Installation.generate_layouts],
  [`LayoutPlan`][wled_conductor.layout_plan.LayoutPlan],
  [`mark_boundary()`][wled_conductor.installation.Installation.mark_boundary]
