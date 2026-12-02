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

A preset can also hold a **playlist**: a list of preset ids, each shown
for a set time. [`sync_save_playlist()`][wled_conductor.installation.Installation.sync_save_playlist]
saves one under one id everywhere. Every controller runs its own copy on
its own clock, playing its own presets under those ids, so a playlist of
synced presets cycles the whole look together. The controllers start in
step and drift apart slowly; loading the playlist again re-aligns them.
WLED's shuffle option would shuffle each controller differently, so it
isn't offered. A playlist's record carries no layout: wled-conductor
doesn't see the playlist move from preset to preset.

## Custom palettes

WLED has two kinds of palette:

Built-in palettes
:   Compiled into the firmware, with fixed ids: the same 71 (0–70) on
    every release since 0.14, plus Traffic Light (71) from 16.0. Ids
    0–5 draw from the segment's own colors.

Custom palettes
:   Gradients you upload, such as with WLED's palette editor
    (`/cpal.htm`). WLED stores each as a file, `/palette<slot>.json`,
    and gives it no name, only an id, which depends on firmware:

    | Firmware | Custom palette ids | Usermod palette ids |
    |---|---|---|
    | 16.0 and later | count down from 200 (200, 199, ...) | 201–255 |
    | before 16.0 | count down from 255 (255, 254, ...) | none |

    So slot 0 is id 200 on one controller and id 255 on another.
    ESP8266 controllers hold at most 10 custom palettes; others hold far
    more. A gradient has at most 18 stops.

A palette value (`inst.palettes.Lava`) names the palette rather than
its id, and each controller resolves it to its own id when it's queued,
like an effect value. A custom palette's name is the one it was shared
under, else `Custom<slot>`.

[`push_palette()`][wled_conductor.installation.Installation.push_palette]
writes identical gradient data to every target **in one slot**, and
records it under a name:

- **Choosing the slot.** By default, the slot the name already has, so
  pushing a name again replaces that palette in place. Otherwise the
  lowest slot free on every target: the one a plain upload would get
  next on the busiest controller. On the others, WLED fills the gap with
  placeholder palettes, and you get a warning saying so.
- **The name.** `push_palette(stops, "dusk sky")` makes
  `inst.palettes.DuskSky` (and `inst.palettes["dusk sky"]`) that
  palette on every controller it was written to, at whatever id that
  controller uses. A name that reads as a built-in palette (`"lava"`) is
  refused. The name lives only in wled-conductor: WLED stores no names
  for custom palettes, and its own UI lists each one as `~ Custom <slot> ~`,
  the same number as `Custom<slot>`.
- **Mixed firmware.** Controllers before and after 16.0 get the same
  slot, so different ids; the value resolves to each one's own. A raw id
  doesn't: `pal(200)` is slot 0 on 16.0 and a different slot before.
- **Failures.** A controller with no free slot fails on its own, with
  the reason, and the rest still get the palette.

There are three ways to get a palette into `push_palette()`:

| You have | Use |
|---|---|
| A palette made in WLED's editor on one controller | [`propagate_palette()`][wled_conductor.installation.Installation.propagate_palette]: refreshes that controller's palettes, then pushes the palette to the others in the **same slot** |
| An idea, in a notebook | [`palette_builder()`][wled_conductor.installation.Installation.palette_builder]: a stop-by-stop editor with named colors, a preview, and a push button |
| Stops in code | [`build_custom_palette_stops()`][wled_conductor.palette_sync.build_custom_palette_stops] then `push_palette()` |

Every gradient gets an explicit final stop at position 255 before it's
written. Without one, WLED fades the end of the palette to white.

Successful pushes are recorded in `synced_palettes.json`, by slot and
controller hardware identity, with the name. That record is what names
custom palettes in `inst.palettes`, and it lets
[drift checks](drift.md) treat two controllers showing the same synced
palette as matching, even at different ids. A custom palette that wasn't
shared this way can't be compared across controllers.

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

## Palettes and effects

A segment's palette belongs to the segment, not the effect: switching
effects keeps it. Effect values follow that rule. Neither
`inst.fx.Aurora()` nor `inst.fx.Aurora.defaults()` touches the palette.

Some effects name a default palette in their metadata (Aurora's is
50). `inst.fx.Aurora.defaults(with_palette=True)` sets it, as picking
the effect in WLED's UI does, and does nothing to the palette for an
effect without one. Once set, it's an ordinary palette: switch to
Blink and Blink runs on Aurora's palette until something sets
another. WLED's UI behaves the same way, which is why a palette can
seem to follow you from one effect to the next.

Palette 0 (`inst.pal.Default`) doesn't mean "the effect's palette".
Most effects draw their segment colors on it instead of a palette:
Aurora on palette 0 shows only its three colors. A few effects fall
back to a built-in palette on it (the effect's default palette from
16.0.0, a fixed table on earlier firmware).

## Related

- [Presets and palettes guide](../guides/presets-palettes.md)
- [Firmware and hardware](firmware.md)
- API: [`sync_save()`][wled_conductor.installation.Installation.sync_save],
  [`push_palette()`][wled_conductor.installation.Installation.push_palette],
  [`palette_sync`][wled_conductor.palette_sync]
