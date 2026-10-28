# Roadmap

Open work only. When something is done, delete its bullet; the commit
that did it is the record. When a plan changes, rewrite the bullet in
place.

## Before a public release

- LICENSE, CI, CONTRIBUTING.
- Host the docs site (it builds locally with `mkdocs build`).
- Publish to PyPI as `wled-conductor`. The name was unregistered when
  last checked; recheck before publishing.
- Sweep the tree for installation-specific references (real IPs, segment
  and controller names). The test suite still uses the maintainer's
  installation names (`t0`/`t1`, trunk/branch); the docs use the
  generic pergola example.

## Known bugs

- **A lone boundary marker produces overlapping, duplicate-named
  regions.** `_partition_bus_into_regions()` names the regions on both
  sides of a single `trunk_end` "trunk", and both include the marker's
  pixel, so `generate_layouts()` emits two overlapping segments with the
  same name. The docs tell users to mark both sides of a seam; the
  generator should either make a lone marker a seam or warn.

## Design questions

- **Command logging.** `Device.update()` prints every command it sends.
  A library should log instead (`logging`), with the notebook workflow
  opting in.
- **Previewing a selection.** There's no public way to ask "which
  segments does this selector match?" without changing anything. A
  `select(...) -> set[str]` on `Installation` (wrapping
  `_select_names()`) would help users and the docs.
- **Layout prefix for presets.** `Installation.curr_layout` is
  installation-wide (set even by `set_layout(name, ctrl_name)`) and only
  `sync_save(prepend_layout=...)` uses it; the per-controller truth is
  `Device.active_layout`. Decide whether `sync_save()` should switch.
- **What a layout switch resets.** A layout resends structural fields,
  but `on` and segment `bri` from the previous look survive on a reused
  id. Whether layouts should carry appearance defaults is open.
- **Regenerating layouts** replaces a layout wholesale
  (`overwrite=True`); per-entry hand edits aren't merged.
- **`where_tags` edge cases:** no quoting mechanism (tag names are plain
  identifiers; restricting tag-name creation is the cheapest fix), and
  unknown tags silently match nothing (a `strict=True` mode was
  considered).
- Expose more of `Bus`'s fields.

## Planned features

- **Mark boundaries from existing segments.** A new user whose
  controllers already have segments cut at the physical boundaries
  (made in WLED's own UI) shouldn't have to find every boundary again
  with `ruler_sweep()`/`bisect_boundary()`. A supported import, e.g.
  `inst.boundaries_from_segments(ctrl_name=None)`, would read each live
  segment's `start`/`stop`, split segments that cross a bus, and record
  `<stem>_start`/`<stem>_end` marks through `mark_boundary()`, so
  `generate_layouts()` can rebuild the same cuts as a named layout.
  Open: naming. WLED segment names (`n`) are free text, often absent or
  duplicated across strings, so they need a mapping to stems (snake_case
  them, ask, or default to `seg<id>`); identical names on different
  buses are fine, since marks are per bus. Also open: whether the
  imported cuts become a layout directly (adopting the live segments
  as-is, no push), and how to handle gaps and overlaps between segments.
- **Runs on layout entries.** `Installation.runs()` derives named runs
  (`t0.pin0.trunk`) from the boundary records, read-only, and the live
  view binds to them. Layout entries don't record runs yet: a
  `LayoutEntry` keeps only resolved global `start`/`stop`, and
  `LayoutPlan` resolves labels to indices at `materialize()`, so the
  physical meaning is lost. Proposed: an entry may also record the runs
  it was built from (e.g. `"runs": ["p0.pin16.beam", "p0.pin18.beam"]`),
  with `start`/`stop` still the authoritative indices WLED is sent.
  Then a non-contiguous entry is just an ordered run list, and a
  re-marked boundary can be detected (the entry's indices no longer
  match its runs) instead of silently drifting. Open: how
  `generate_layouts()` entries record theirs. Known quirk: when two
  markers are 2+ apart but not a `_end`/`_start` pair, the region
  between them includes both marker pixels, so neighboring runs
  overlap by one LED.
- **Live spatial view: what's left.** `capture_view()` reads one live
  frame per controller over the WebSocket feed and plots it on a view
  (strokes bound to runs, stored under `"views"` in the config), with
  segment names and edges, the layout and each controller's stride.
  `generate_view()` lays parallel strings out as columns, and
  `bind_view()` binds a drawing (e.g. SVG) to runs on lit hardware, and
  `stream_view()` draws it live. Measured on
  the tree (WLED 16.0.1, 1040 LEDs per controller): 520 pixels per
  frame, stride 2, about 20 frames/s, so a lone marker on an odd index
  (`illuminate_index()`/`boundary_slider()`) is invisible in the view.
  Remaining, each usable alone:
  - *Binding, what's left.* `Drawing.from_svg()` and `bind_view()`
    (chase over UDP realtime, click to bind) work, and
    `ViewBinding.problems()` lists skipped runs and unused lines. Still
    missing: drawing in a notebook canvas instead of another tool; an
    unmarked boundary (one run lighting two lines) opening
    `BoundarySlider` from the binder instead of a restart; and a
    playback check that chases every bound run on screen and hardware
    together.
  - *Streaming, what's left.* `stream_view()` streams every
    controller (about 19 frames/s each on the tree) and redraws in
    place (about 0.09 s per redraw of the tree's 2080 dots with Agg).
    Not yet used in a notebook with `ipympl`, where redraw cost and
    frame drops at `fps=10` need checking. No auto-reconnect after a
    dropped connection: "Reclaim feed" reconnects by hand.
  - *Hover readout* (controller, LED, segment, effect, RGB, sampled or
    not), and generating views from a layout's tags rather than only
    as columns.
  - *Ledmaps.* With a ledmap active, segments are in mapped index order
    while runs are physical; labels should map through the active
    ledmap (today `capture_view()` warns instead). Needs hardware
    confirmation: whether live frames are in physical or ledmap order.
  - *Arcs* as a second stroke type.
  - *Later, maybe:* camera-based mapping (flash coded patterns, locate
    each LED in photos) replaces drawing with true per-LED positions,
    but is a much larger project. The same view could feed spatial
    selectors, distance-based effects, or generated ledmaps (order runs
    left to right for a sweep; rasterize the view into a 2D ledmap so
    WLED's 2D effects play across the house).
- **Recording a stream.** Capture a `ViewStream` to disk together with
  what produced it, as training data for tools outside the package
  (see the sweep item below). A recording is a directory: frames as a
  `(time, pixels, 3)` uint8 array per controller with timestamps (an
  `.npz`), plus a JSON sidecar holding everything needed to interpret
  and replay it:
  - the look as authored: effect and palette by name with their
    parameter values (`Effect`/`Palette` values, not ids, since ids
    differ between firmware versions and controllers), colors, the
    command actually sent, and the full pushed state at the start and
    on every change during the recording;
  - context: the layout, the view (strokes and runs, so pixels map to
    positions), each controller's firmware version, LED count and
    stride, global `bri`, and its color gamma and current-limiter
    settings (the feed is pre-gamma, so these say how far the LEDs
    differed from it).
  The command is the part to get right first: it's what makes a sample
  replayable at full brightness for judging, and what a recommendation
  maps back to. Frames are the features. At ~19 frames/s, 520 pixels
  and 2 controllers, raw frames are ~3.5 MB a minute, so recordings
  take a frame-rate cap and a duration. Open: one file format for both
  single recordings and a sweep's many (one directory per sample plus
  an index, probably); how long a transition and settle time to skip
  before frames count; whether to record `stride` gaps as they are or
  interpolated (as they are: never store invented pixels).
- **Parameter sweep helpers: invisible harvesting.** Run many looks in
  turn, each recorded as above, without the installation visibly
  changing. The live feed reflects the effect render whatever the
  global brightness, as long as it isn't 0 (and `on` is true), so a
  sweep can run at `bri=1` during the day. Shape: a sweep takes any
  iterable of looks (`Effect` values with parameters, palettes,
  colors), not a fixed grid, so the caller can pass a grid, random or
  Latin-hypercube samples, or whatever an outside model asks for next;
  per look it pushes the look, waits out the transition, records for a
  dwell, and moves on. Sets `bri` (and anything else it changes) back
  afterwards with `snapshot()`/`restore()`, resumes after an
  interruption by skipping looks already recorded, and keeps a sweep
  log. `EffectParam` gives each control's slot, range and default to
  build looks from. The full space is far too big to grid (effects x
  five sliders x three options x ~70 palettes x colors), which is why
  sampling and outside guidance matter more than exhaustive sweeps.
  Out of scope for the package: the rating interface, the learning,
  and the recommendation engine. They consume recordings by their ids;
  their results may later come back as simple rules (e.g. parameter
  ranges that work per effect). Still open: fixed dwell vs.
  wait-for-advance vs. a live widget slider for manual sweeps, which
  the same machinery serves.
- **Cross-controller effect timebase sync.** WLED's `tb` field and UDP
  sync groups need research.
- **Matching independently created custom palettes.** Detect
  near-duplicate custom palettes made separately on different
  controllers, confirm interactively, then make them identical at one
  shared id, repointing segments, layouts and presets that used the old
  ids. Approach: CIELAB distance over each palette's 16 anchor colors
  (what `/json/palx` reports), RMS-aggregated, thresholded; union-find
  to group more than two controllers. Needs a real-hardware noise-floor
  measurement before a threshold can be chosen, and must not match
  WLED's gray placeholder palettes. `DiffContext.palette_identity` is
  the hook (it resolves synced palettes by name today); unsynced
  cross-device custom palettes are `UNRESOLVED` until then. Matched
  palettes would be recorded in `SyncedPaletteStore` under one name, so
  they resolve to one palette value.
- **Preset content drift.** `sync_coverage()` only checks the store's own
  records. The `LOOK` diff kind is the building block for comparing
  preset content across controllers; automated content replay for
  backfilling a new controller is out of scope for `sync_save()`.
- **Cross-device segment identity** (which segment on another controller
  is "the trunk") and layout short names.
- **Non-contiguous segments.** One named segment made of runs that
  aren't adjacent in the physical index (every window frame on the
  house, or the odd strings' upper branches), so a single effect flows
  through them in a chosen order instead of restarting per piece. Tags
  plus `where_tags` already address scattered segments together, but
  each one still runs its own copy of the effect.
  - *Mechanism.* WLED's ledmap remaps logical index to physical index
    for the whole controller: `ledmap.json` plus `ledmap1.json`..
    `ledmap9.json`, uploaded as files (as `write_custom_palette()`
    uploads palettes), selected by the state's `ledmap` field
    (`State.ledmap`). Segment `start`/`stop` are then in mapped order.
    A non-contiguous entry is an ordered run list (each run optionally
    reversed); the generator lays those runs out consecutively in the
    logical index, then every remaining physical LED in its own order,
    so ordinary entries in the same layout still work. Each layout that
    needs a map owns one map slot, and `set_layout()` loads it.
  - *Constraints.* One map is active per controller and applies to
    every segment, so the layout and its map switch together. A map
    can't span controllers: a composite across controllers remains a
    tag group, with no effect continuity between them. 10 map slots
    per controller cap how many such layouts can exist. Maps are
    per-LED JSON, so ESP8266 memory needs checking.
  - *Effect on existing code.* Boundary finding (`ruler_sweep()`,
    `bisect_boundary()`, `boundary_slider()`) and run records are
    physical; they must run with no map active or translate through
    it. `layout_drift()` and sync would need to compare the active
    `ledmap`, which `State.ledmap` doesn't today. Whether presets
    record and restore `ledmap` needs confirming.
  - *Needs hardware confirmation:* switching `ledmap` at runtime
    without a reboot, and a map's memory use on ESP8266.

## Needs real-hardware confirmation

- What the live feed shows relative to the LEDs. Measured on the tree
  (`wled_tree_probe.py brightness`, a solid segment): global `bri` 255,
  128 and 1 all give the same feed colors; `bri` 0 turns the light off
  (`on: false`) and the feed goes black, as with `on: false` itself.
  Segment `bri` is in the feed, but not linearly (128 gave 78% of each
  channel). Color gamma correction (2.8 on the tree) is applied after
  the feed, so the feed shows pre-gamma colors and a recording must
  store the gamma setting for anyone judging what the LEDs looked like.
  The current limiter is off on the tree (`maxpwr` 0), so its effect
  on the feed is untested. Still to confirm: whether `bri=1` is dark to
  the eye at night, and how transitions show in the feed.
- `bind_view()` end to end. The chase, binding moving it to the next
  run, and the release are confirmed on the tree (`wled_tree_probe.py
  chase`); the widget itself is tested only against fakes. Never used
  in a notebook: `ipympl` click-picking (the 5% tolerance, nearest-end
  direction), the line-number fallback without `ipympl`, redraw speed,
  and saving. Needs an installation that isn't parallel strings (the
  house, once wired): draw it, export SVG, check `Drawing.from_svg()`
  gets one line per run from that tool's output (Inkscape groups and
  transforms), bind every run in a notebook, then `capture_view()` the
  result with a known look and check each segment label sits on its
  part of the drawing.
- `push_palette()`/`propagate_palette()`/`PaletteBuilder`: that the
  upload lands, the slot-to-id math matches the device's `/json/palx`
  on both pre-16 and 16+ firmware, and the terminal stop prevents the
  fade to white. Use `wled_fleet_probe.py`.
- The preset-load refresh in `Device.update()`: WLED's `handlePresets()`
  timing race is unconfirmed, and a running playlist's ongoing changes
  aren't tracked.
- Sporadic `WLEDInvalidResponseError` on ESP8266: confirm it's the
  truncated-response case.
- `State` responses can include an `error` field, which isn't modeled
  and trips the unknown-field warning.
- Pre-16 firmware paths: low priority while every controller moves to
  16+.

## Maintainer's installation

Specific to the maintainer's own hardware; not package work.

- `lamp.json` is drafted but not copied into
  `~/.wled_conductor/installations/`. Open: `columns` ends at 84 while
  `single`/`split` end at 83 (a possible off-by-one), and `split`'s
  `n=` values differ from its config names, so `set_layout("split")`
  warns.
- `scratch.ipynb`'s `TREE`/`TREE_UNNAMED` cells use the list form of
  `named_segments` and raise; wrap each as `{"<layout_name>": [...]}`.
- The house controllers (`h0`/`h1`/`h2`) wait on hardware work, then
  need a `LayoutPlan`-based config built from real boundary data.
- Confirm or fix the custom palette ids affected by the 16.0 renumbering.
- Decide whether one installation should span the tree and the house.
