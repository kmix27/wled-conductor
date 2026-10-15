# Palettes and presets

A look you like should be reachable from anywhere: the WLED app, a
physical button, a schedule, or one line of Python. That means saving it
as a WLED **preset**, and if it uses a palette you made, uploading that
**custom palette**. Both live on each controller separately, so in a
multi-controller installation the hard part is making them line up.

## Presets

A WLED preset is a saved state, stored on the controller under an id
from 1 to 250. Each controller has its own presets, so "preset 7" on one
board can be anything on another.

[`sync_save()`][wled_conductor.installation.Installation.sync_save]
saves the current look as a preset under **one id on every controller**:

- **Choosing the id.** By default it takes the lowest id that's free on
  every targeted controller. Give `id=` for a specific one, or
  `id=(20, 30)` to pick within a range.
- **What's saved.** Segment bounds are included (`save_segment_bounds`,
  on by default), so loading the preset also restores the layout: WLED
  puts the segments back, and `sync()` takes on that layout's segment
  names and tags, even in a new session.
  Brightness is left out by default (`save_brightness`), so a preset
  doesn't override the master brightness.
- **The name.** The current layout's name is prefixed (`boundary:dusk`)
  unless `prepend_layout=False`. WLED limits preset names to 32 bytes,
  and a longer name raises before anything is written.
- **Pending changes ride along.** Anything queued in the chain is pushed
  as part of the save. A queued preset load (`state(ps=...)`) is pushed
  first, on its own, so the save captures the loaded preset rather than
  racing it.

Every save is recorded locally, by preset id and controller hardware
identity, together with the layout each controller was on. That record
is how loading the preset (`state(ps=...).sync()`) knows which layout is
live again. It also lets
[`sync_coverage()`][wled_conductor.installation.Installation.sync_coverage]
tell you which controllers are missing which synced presets, for example
after you add a controller.

## Custom palettes

WLED has two kinds of palette:

Built-in palettes
:   Compiled into the firmware, with fixed ids. Their names are in
    `inst.p0.palette_names`.

Custom palettes
:   Gradients you upload, such as with WLED's palette editor
    (`/cpal.htm`). They have no names, only ids, and the ids depend on
    firmware:

    | Firmware | Custom palette ids | Usermod palette ids |
    |---|---|---|
    | 16.0 and later | count down from 200 (200, 199, ...) | 201–255 |
    | before 16.0 | count down from 255 (255, 254, ...) | none |

    ESP8266 controllers hold at most 10 custom palettes; others hold far
    more. A gradient has at most 18 stops.

[`push_palette()`][wled_conductor.installation.Installation.push_palette]
writes identical gradient data to every target **at one shared id**:
the lowest id that's free on all of them. That id is the one a plain
upload would get next on the busiest controller; on the others, WLED
fills the gap with placeholder palettes, and you get a warning saying
so. A controller with no free slot fails on its own, with the reason,
and the rest still get the palette.

!!! warning "Mixed firmware"
    Controllers before and after 16.0 number custom palettes from
    different bases, so no single id means the same slot on both. A push
    whose targets span the two raises before writing anything; push to
    each group separately.

There are three ways to get a palette into `push_palette()`:

| You have | Use |
|---|---|
| A palette made in WLED's editor on one controller | [`propagate_palette()`][wled_conductor.installation.Installation.propagate_palette]: refreshes that controller's palettes, then pushes the palette to the others at the **same id** |
| An idea, in a notebook | [`palette_builder()`][wled_conductor.installation.Installation.palette_builder]: a stop-by-stop editor with named colors, a preview, and a push button |
| Stops in code | [`build_custom_palette_stops()`][wled_conductor.palette_sync.build_custom_palette_stops] then `push_palette()` |

Every gradient gets an explicit final stop at position 255 before it's
written. Without one, WLED fades the end of the palette to white.

Successful pushes are recorded in `synced_palettes.json`, mirroring
presets.

## Effects across firmware

Effect ids differ between firmware versions. An effect value
(`inst.fx.Breathe()`) names the effect instead, and each controller
resolves it against its own effect list when it's queued: the id, the
slot each parameter is on, and whether that firmware has the effect
and parameter at all. A controller that doesn't fails the call before
anything is queued.

The effect classes are generated from every WLED release from 0.14.0
(the first with effect metadata) to 16.0.1. Across those releases no
effect was renamed, so a class means the same effect everywhere. What
does change:

- **Effects come and go.** 0.15.0 added Rotozoomer; 16.0.0 added the
  particle-system effects and dropped Police and Meteor Smooth. Each
  class's description gives its range.
- **Controls get added.** Many effects gained sliders and checkboxes
  in 0.15.0 and 16.0.0 (16.0.0 added Smear to a dozen 2D effects). Setting
  one on a controller whose firmware lacks it raises an error naming
  the controller and what it takes.
- **Controls get relabelled.** Where only the label changed (Freqmatrix
  `sensivity` to `sensitivity`, Rolling Balls `collisions` to
  `collide`, ...), the class keeps the newer name and older firmware
  resolves it. Where the control's behavior changed with it (Scanner's
  `fade_rate` became `trail`, Scrolling Text's `overlay` became
  `custom_font` on the same slot), the class has both names, each valid
  only on its own releases.

Effects a controller reports that aren't in the generated classes (a
usermod, or firmware newer than 16.0.1) still work, through classes
built from the controller's own metadata; editors just can't show
their signatures. See
[Building looks](../guides/looks.md#effects-and-palettes).

## Related

- [Presets and palettes guide](../guides/presets-palettes.md)
- [Firmware and hardware](firmware.md)
- API: [`sync_save()`][wled_conductor.installation.Installation.sync_save],
  [`push_palette()`][wled_conductor.installation.Installation.push_palette],
  [`palette_sync`][wled_conductor.palette_sync]
