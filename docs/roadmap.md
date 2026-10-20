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
- **Parameter sweep helpers** over effect values: `EffectParam` gives
  each control's slot, range and default. Open: fixed dwell vs.
  wait-for-advance vs. a live widget slider.
- **Cross-controller effect timebase sync.** WLED's `tb` field and UDP
  sync groups need research.
- **Unsynced custom palettes addressed installation-wide.**
  `inst.palettes.Custom1` reaches each controller's own slot 1,
  whatever it holds. Using one should warn when the slot is synced on
  only some controllers, or holds different gradients, and offer the
  fix: the `propagate_palette()` call when the gradients match, or a
  move to a free slot then propagate when they don't. Where it can't do
  what's expected (synced on p0 and p1, nothing in that slot on p2), it
  should raise with the propagate command. `PaletteCatalog.report()`'s
  rows (`synced_on`, `missing`, `clashes`) are the data this needs.
  The same fix-it commands also go in the report's note column
  (`_row_cells()` in `palettes.py`), after its "`<name>` differs on
  `<controllers>`" text, so `show()` and the warnings suggest the same
  fix.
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
- **Non-contiguous segments** through a `ledmap.json` remap: last, if
  ever.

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
