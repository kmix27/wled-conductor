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
- **Physical runs: a layer under named segments.** Prerequisite for the
  live spatial view and non-contiguous segments, so settle it first. A
  *run* is one boundary-to-boundary LED range on one bus, named and
  keyed like `BoundaryIndexStore` records (controller identity, bus,
  start and end labels), so it never changes when segments do. Runs are
  derived from recorded boundaries (`_partition_bus_into_regions()`
  already computes them, unnamed and transient). Today a `LayoutEntry`
  keeps only resolved global `start`/`stop`; `LayoutPlan` resolves
  labels to indices at `materialize()` and the physical meaning is
  lost. Proposed: an entry may also record the runs it was built from
  (e.g. `"runs": ["s2.beam", "s4.beam"]`), with `start`/`stop` still
  the authoritative indices WLED is sent. Then the live view labels by
  run, a non-contiguous entry is just an ordered run list, and a
  re-marked boundary can be detected (the entry's indices no longer
  match its runs) instead of silently drifting. Open: run naming (the
  boundary label stems, e.g. `trunk`, are the obvious source), whether
  runs live in the boundary store or the installation config, and how
  `generate_layouts()` entries record theirs.
- **Live spatial view.** An on-screen view of what every controller is
  showing, laid out the way the LEDs sit physically, with labels that
  say what each region of pixels is. The source is WLED's WebSocket live feed (the
  UI's Peek): send `{"lv": true}` on `/ws` and the controller pushes
  binary frames, `b"L"`, a version byte (1 = 1D; 2 = 2D, followed by
  width and height), then RGB triplets. No custom firmware: the
  `/json/live` endpoint (`WLED_ENABLE_JSONLIVE`) carries the same
  downsampled pixels by polling. Measured on the tree (WLED 16.0.1, 1040
  LEDs per controller): 520 pixels per frame, stride 2, and frame pixel
  `k` is LED `2k` -- odd LEDs never appear, so a lone marker on an odd
  index (e.g. `illuminate_index()`/`boundary_slider()`) is invisible in
  the view. Compute the stride per frame (LED count / frame pixels),
  don't assume 2. The firmware serves one live client per controller,
  so the view and an open WLED UI Peek steal the feed from each other;
  surface that rather than freezing.
  - *Geometry is physical, labels are live.* A view places physical
    runs (see above), never segments, so it survives every layout
    switch. Each render overlays the active layout's segment boundaries
    and names, the layout name and each controller's stride. With a
    ledmap active, segments are in mapped index order while runs are
    physical; the renderer maps through the active ledmap to place
    segment labels.
  - *Strokes.* A view is a set of strokes: a straight line in drawing
    coordinates bound to one run, with a direction.
    LEDs are spaced evenly along the stroke and drawn as dots at true
    positions (a scatter, not a cell grid), so diagonals, corners,
    gaps and uneven LED density need nothing special. Unsampled LEDs
    are drawn filled from their neighbors and marked as unsampled.
    Arcs are a possible later stroke type.
  - *Authoring by drawing and binding, never typed coordinates.* Draw
    the strokes in any tool and import its SVG (or draw in a notebook
    canvas). Then bind with the installation lit: a widget walks each
    bus from its data-in end, lights the next run with a chase, and
    the user clicks the matching stroke near
    the end the chase starts from (one click picks stroke and
    direction); an unmarked boundary opens `BoundarySlider`. Then
    validate: every LED on every bus bound, no stroke bound twice, and
    a playback chase shown on screen and hardware together. A uniform
    installation (the tree: 16 equal vertical strings) gets its view
    generated from a layout, e.g. from the `string` layout's tags, with
    no drawing.
  - *Phases,* each usable alone: (1) the view model, its config schema
    (user data next to `named_segments`) and a labeled still render of
    one frame; (2) SVG import and live binding, about as large as the
    viewer itself; (3) live streaming into the same renderer, throttled
    (a full matplotlib redraw per frame is too slow; update the plot
    data in place); (4) hover readout (controller, LED, segment, effect,
    RGB, sampled or not) and view generation from layouts. Get the
    schema right first; the rest builds on it.
  - *Later, maybe:* camera-based mapping (flash coded patterns, locate
    each LED in photos) replaces drawing with true per-LED positions,
    but is a much larger project. The same view could feed spatial
    selectors, distance-based effects, or generated ledmaps (order runs
    left to right for a sweep; rasterize the view into a 2D ledmap so
    WLED's 2D effects play across the house).
  - *Needs hardware confirmation:* whether live frames are in physical
    or ledmap order when a ledmap is active.
- **Parameter sweep helpers** over effect values: `EffectParam` gives
  each control's slot, range and default. Open: fixed dwell vs.
  wait-for-advance vs. a live widget slider.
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
