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

## Design questions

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
  `generate_layouts()` entries record theirs.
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
    (in the page or a widget; chase over UDP realtime, click to bind,
    split a run that lights two lines) work, lines drawn in the page
    bind the same way (`edit_view()`, "Bind unbound lines"), and
    `ViewBinding.problems()` lists skipped runs and unused lines. Still
    missing: a playback check that chases every bound run on screen
    and hardware together.
  - *Streaming, what's left.* `stream_view()` streams every
    controller (about 19 frames/s each on the tree) and redraws in
    place (about 0.09 s per redraw of the tree's 2080 dots with Agg).
    Used with `ipympl` on the house: the plot fills a small band of the
    figure, ipympl's zoom and pan are clunky, and the segment labels
    pile up wherever runs are short and close together (the porch
    window), hiding the dots. Redraw cost and frame drops at `fps=10`
    under `ipympl` still need measuring. No auto-reconnect after a
    dropped connection: "Reclaim feed" reconnects by hand.
    `serve_view()`'s page is the way to watch; `stream_view()` stays
    as the in-notebook option.
  - *Generating views from a layout's tags* rather than only as
    columns.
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
- **Recording a stream: what's left.** `ViewStream.record()`,
  `start_recording()` (open-ended, written in chunks), `record_view()`
  and the browser page write a view's frames (`.npz`, as sent, stride
  gaps left out) into a folder of choice, and a sidecar with the look
  by name, the command where the push log still matches, every state
  change and push while recording, and per-controller firmware,
  stride, gamma and limiter settings.
  Measured on the tree (WLED 16.0.1): 19 frames/s per controller, and
  about 85 KB for 5 seconds of both controllers, compressed. Remaining:
  - *Playback:* a recorded frame back as a `ViewCapture` to plot, and
    a recording played through the stream's figure.
  - *Current draw:* the sidecar records the limiter's settings, not
    whether it was limiting. WLED's `info.leds.pwr` (estimated mA)
    arrives with every state push and could be kept alongside.
  - Not yet used in a notebook alongside an `ipympl` stream's redraws.
  - *Recordings in progress after a crash:* a directory without a
    sidecar keeps its `frames_<ctrl>.part` files, which nothing
    recovers or cleans up yet.
- **Browser live view: what's left.** `serve_view()` serves one
  installation's view at `/view/<installation>`: any number of tabs on
  the installation's shared feeds, zoom/pan/hover, layout and feed
  status in the header, recording from the page under
  `recordings_root`, and binding (`bind_view()`, or "Bind a drawing…"):
  click the lit run's line, from any tab, with stale clicks refused by
  step; a 2.5 s chase with a green start whatever the run's length; and
  "Lights two lines?" to split a run, written to the boundary store
  only on Save. Editing (`edit_view()`, or "Edit view" / "New view… →
  Draw it here"): drag ends and lines with snapping, draw, delete,
  reverse, assign runs, undo/redo, save, from any tab, and binding the
  lines with no run on lit hardware. Remaining, each usable alone:
  - *Binding in the page, what's left:* binding by line number (the
    widget has it; the page relies on zooming when lines overlap); a
    hover preview of the line a click would pick, which needs `pick()`
    in JavaScript or a request per move, so it waits for a reason;
    choosing the controller when starting from the page (`ctrl` is in
    the endpoint, not the form); and whether `bind_view(widget=True)`
    and `BinderWidget` stay once the page has bound a real drawing.
  - *Editing, what's left:* lighting the selected line's run on the
    hardware while editing (today only "Bind unbound lines" lights
    runs, so a run picked by name is placed from its id alone);
    dragging two joined ends together (a drag moves one line's end and
    separates a corner); and touch handles sized for a phone. Used in
    a browser against a fake tree; not yet on the house.
  - *Fixed pitch.* Today a line's length is free and its run's LEDs
    are spread evenly along it, so drawing units mean nothing and two
    runs of the same pitch can come out with different spacing. A view
    could carry its LEDs' pitch, e.g. `"pitch": 50` with drawing units
    in millimetres for the house's 50 mm strings, so a run's line is
    always `run.len * pitch` long and the drawing is to scale. Then:
    a line bound to a run keeps that length: dragging an end turns the
    line about its other end instead of stretching it, Shift still
    gives 45°, and drawing a line for a run takes only its start and
    direction from the drag. A line with no run stays free until it's
    bound (in the page or by "Bind unbound lines"), when it takes its
    run's length from its first-LED end. The grid and the selected
    line's panel read in real units (length, and how far an unfitted
    line is from `len * pitch`). The gaps between runs (a jumper
    across a corner, a run behind a downpipe) stay free; only a run's
    own line is fixed. Since `Stroke.positions()` puts each LED at the
    middle of its share, end-to-end strokes at one pitch keep that
    pitch across the joint. Open: the action that fits an existing view
    to a pitch (each stroke rescaled about its start, its middle, or
    along chains of joined strokes so corners stay joined); a pitch
    per run or bus as well as per view, for installations mixing strip
    densities (30/60/144 per metre); whether `Drawing.from_svg()`
    takes a scale, so an SVG drawn in millimetres binds to scale; and
    what `View.columns()` (one unit per LED, pitch 1 in effect) should
    say. The `"pitch"` key needs `View.from_json()`/`to_json()`, and
    rides into recordings' sidecars with the view. Real distances also
    feed the spatial selectors and distance-based effects under "Live
    spatial view".
  - *Recording playback* in the page, with a scrubber (with
    "Recording a stream"'s playback).
  - *Several installations at once* (the tree and the house). The unit
    stays one installation's page; the trade-off is between giving
    each its own window and showing them together in one.
    - A window per installation works today: the window manager
      arranges them (a tall tree and a wide house each fill their own
      window), Record is unambiguous, and one installation's stalled
      feed can't disturb the other's page. Costs: more windows, no
      single overview, and recording both at once means pressing
      Record twice, on two timelines.
    - One window for every active installation: one place to look, and
      a combined recording on one timeline becomes possible. Costs:
      tiling wastes space when shapes differ (or a switcher hides one
      at a time), every control has to say which installation it acts
      on, and the page has to find every server.
    - The deciding constraint is the process. An `Installation` lives
      in a kernel, and each installation's `serve_view()` is its own
      server on its own port, even with both in one kernel. One window
      needs discovery: each server registers itself (pid, port,
      installation) in `~/.wled_conductor/servers.json`, removes itself
      on `stop()`, and is pruned when its pid is gone. Browsers allow
      WebSockets across ports, but the server refuses any `Origin` that
      isn't its own page, so a page from one server showing another's
      installation needs the registry's servers added to each one's
      allowed origins (same host, registered ports only). The registry
      also lets a second kernel's `serve_view()` of an installation
      that's already served refuse and link to the first, instead of
      taking over its feeds; within one kernel a second `serve_view()`
      already replaces the first.
    - Plan: the registry and an index page at `/` listing every served
      installation on this machine (today `/` redirects to the
      server's one page); then an "all" page that tiles the
      per-installation pages, as a thin layer over the same page.
  - *Auto-reconnect.* A feed that ends (a controller rebooting) stays
    ended until "Reclaim feed"; a tab whose server went away retries
    the same address every 2 seconds, which finds a restarted server
    only on a fixed `port`.
  - *Tests of the page in a browser* are deferred; the wire-format
    tests carry its inputs, and its logic is kept to geometry and
    drawing.
  - *Stays:* `capture_view()`'s matplotlib plot (stills, the docs site)
    and `stream_view()` for watching inside a notebook.
- **Parameter sweep helpers: invisible harvesting.** Run many looks in
  turn, each recorded with `ViewStream.record()`, without the
  installation visibly changing. The live feed reflects the effect render whatever the
  global brightness, as long as it isn't 0 (and `on` is true), so a
  sweep can run at `bri=1` during the day. Shape: a sweep takes any
  iterable of looks (`Effect` values with parameters, palettes,
  colors), not a fixed grid, so the caller can pass a grid, random or
  Latin-hypercube samples, or whatever an outside model asks for next;
  per look it pushes the look, waits out the transition, records for a
  dwell, and moves on. Sets `bri` (and anything else it changes) back
  afterwards with `snapshot()`/`restore()`, resumes after an
  interruption by skipping looks already recorded (by canonical look,
  `look_hash` in the recordings index), and keeps a sweep log. `EffectParam` gives each control's slot, range and default to
  build looks from. The full space is far too big to grid (effects x
  five sliders x three options x ~70 palettes x colors), which is why
  sampling and outside guidance matter more than exhaustive sweeps.
  Out of scope for the package: the rating interface, the learning,
  and the recommendation engine. They consume recordings by their ids;
  their results may later come back as simple rules (e.g. parameter
  ranges that work per effect). Still open: fixed dwell vs.
  wait-for-advance vs. a live widget slider for manual sweeps, which
  the same machinery serves; whether a sweep simply records into a
  folder of its own (`folder=`, whose `index.jsonl` it can resume
  from), each sample a recording as today; how long a dwell a look needs (one that cycles over time,
  like Colorloop, needs more than one cycle, or its frames depend on
  when they were taken); and how long a transition and settle time to
  wait before recording (recordings stamp every push and state change, so a
  consumer can also trim afterwards).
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
  - *Worked case: the house's porch window* (h1, pins 0 and 1, 168 +
    102 px). A frame with two center verticals, wired so both strings
    cross between frame and verticals: the top and bottom edges are
    three parts each, on two buses, 10 parts in all. Remapped as the
    center verticals bottom to top, then the frame as one clockwise
    loop from the top-left corner, it's 6 parts and the frame is one
    203-px logical range. Its first 168 logical LEDs happen to end on
    a corner, so today's per-bus partition still lands on part ends;
    with the frame first, no starting corner does.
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
    it. Markers are stored per `BusIdentity` at bus-local indices with
    no record of which index space they were taken in, so a marker set
    under one map silently mislabels under another or none.
    `generate_layouts()` and `runs()` cut the logical index at physical
    bus lengths, so once a map moves LEDs between buses, `sN`, the
    per-bus parts and the `string` layout no longer describe a wire,
    and a part can be split at a point that is not one of its ends.
    `layout_drift()` and sync would need to compare the active
    `ledmap`, which `State.ledmap` doesn't today. Whether presets
    record and restore `ledmap` needs confirming.
  - *Authoring.* A map should be generated from named physical runs
    (boundaries plus each run's direction), never from hand-written
    indices, and checked by lighting each logical run in turn: a
    run's direction inferred from part order is wrong wherever a
    jumper wire skips back.
  - *Needs hardware confirmation:* switching `ledmap` at runtime
    without a reboot, whether a map shorter than the LED count leaves
    the remaining LEDs unmapped, and a map's memory use on ESP8266.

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
  chase`); the page and the widget are tested only against fakes (the
  page's script also in JavaScriptCore). Not yet used for a real
  binding: clicking with the 5% tolerance and nearest-end direction,
  the 2.5 s chase on the house's short runs, splitting, and saving. Needs an installation that isn't parallel strings (the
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
- `sync_save_playlist()`: that the `"o": true` save lands as a playlist
  preset on the fleet's firmware and starts on every target, and how far
  controllers running the same playlist drift apart over an evening.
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
