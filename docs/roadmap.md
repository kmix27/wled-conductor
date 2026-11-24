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

- **Regions between markers ignore which side a marker belongs to.**
  `_partition_bus_into_regions()` makes every gap of 2+ LEDs between
  consecutive markers a region that includes both marker pixels, and
  names it after any non-sentinel stem on either side, whatever the
  markers' roles. It feeds the `boundary` layout, the overlay layouts
  and `runs()`, so all three inherit it. On a 100-LED bus:
  - a lone `trunk_end@49` gives `trunk` 0-49 *and* `trunk` 49-99: two
    overlapping segments with the same name;
  - `a_end@10`, `b_end@20` gives `a` 0-10, `a_to_b` 10-20 (with an
    ambiguity warning) and `b` 20-29: the LEDs after `b_end` are named
    `b`, and neighbors overlap by one LED.

  Fix: a `_start` pixel belongs to the region after it and an `_end`
  pixel to the region before it. A region is named by its own markers
  (the `_start` on its left, the `_end` on its right) and is `unnamed`,
  with a warning, when neither is its own. So `trunk_end@49` gives
  `trunk` 0-49 and `unnamed` 50-99, and the second case gives `a` 0-10,
  `b` 11-20 and `unnamed` 21-29. A `_start`/`_start` pair 1 apart then
  gives a 1-LED region instead of being dropped as a seam. Tests: the
  partition directly (lone `_start`, lone `_end`, `_end`/`_end`,
  `_start`/`_start`, seams 1 apart, markers on the bus's first and last
  pixel), plus the duplicate-name case through `generate_layouts()` and
  `runs()`. Existing views and layouts store resolved indices and
  don't move; regenerating them can shift a run edge by one LED where
  the overlap was.
- **A discarded binder keeps chasing.** A `ViewBinder`'s chase task
  sends UDP realtime frames (each held 2 s) to the current run's
  controller, and stops only once every run is bound or skipped, on
  "Stop lights", or when the kernel stops. A binder that's discarded
  mid-binding, such as the first widget when the `bind_view()` cell is
  run again, keeps chasing its current run (run 0 if it never got a
  click), so that controller stays in realtime mode for as long as the
  kernel runs: WLED reports `live` from the notebook machine, the WLED
  app shows "receiving live UDP data", and the controller's own effects
  don't show. On the house, h0 was held this way after the view was
  saved. Fix: the installation keeps its current binder, and
  `bind_view()` stops it (cancel the chase, release the controller)
  before starting a new one; the chase also stops after an idle period
  with no binding (a few minutes), saying so in the widget, and "Stop
  lights" becomes a toggle that can light the current run again. Tests:
  a second `bind_view()` cancels the first binder's chase and releases
  its controller; the idle stop releases and the toggle resumes.
  Workaround: cancel the tasks whose coroutine is `ViewBinder._chase`,
  then `release_realtime()` that controller, or restart the kernel.
- **`stream_view()` ignores the view's shape.** Its figure is always
  10 x 8 inches, while `capture_view()`'s plot sizes the figure from the
  view's aspect ratio. A wide view (the house is about 2.5:1) fills a
  thin band of a mostly empty figure, and in VS Code the canvas can be
  wider than the cell and get cropped. Fix: size the stream's figure
  the way `ViewCapture.plot()` does, sharing one helper. Test: a wide
  and a tall view each get a figure matching their aspect.
- **No public way to preview a selection.** Nothing answers "which
  segments would this selector change?" without changing them; the
  answer lives in the private `_select_names()` (names) and
  `_resolve_selector()` (per-controller ids). Fix: `Installation.select()`
  taking exactly `seg()`'s selectors (`seg_kwd`, `seg_id`, `seg_tags`,
  `tag_mode`, `where_tags`, `exclude_kwd`) and returning the matched
  names in controller and id order. It resolves through the same code
  path `seg()` uses, so a preview can't disagree with what a call would
  target. With `seg_id` alone, which matches by id rather than by name,
  it returns the names of the segments at those ids. Docs: the
  Addressing guide shows it next to each selector form; the API page
  lists it. Tests: every selector form, combined selectors, an empty
  match, and agreement with the ids `seg()` queues for the same
  selector.
- **The package prints instead of logging.** `Device.update()` prints
  every command it sends, and `bisect_boundary()` progress and the
  `sync_save()` and `push_palette()` summaries print too, so a caller
  can't silence or redirect them. Background work makes this worse: a
  print from a task lands in whichever notebook cell ran last, and the
  browser live view will run in the background, so fix this before it.
  Fix: a module logger (`logging.getLogger(__name__)`) for these
  side-effect messages (commands at `DEBUG`, summaries and progress at
  `INFO`), plus a one-call opt-in for notebooks that shows them as
  today. Display methods (`show()`, the sync and palette reports,
  `to_python()`) keep printing: printing is what they're for. Tests:
  the messages reach the logger at the right level, nothing prints
  without the opt-in, and the opt-in shows them. Docs: rewrite
  `concepts/sync.md`'s "Every push prints the command it sent" around
  the logger and the opt-in, and show the opt-in on the Getting started
  page.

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
    Used with `ipympl` on the house: the plot fills a small band of the
    figure, ipympl's zoom and pan are clunky, and the segment labels
    pile up wherever runs are short and close together (the porch
    window), hiding the dots. Redraw cost and frame drops at `fps=10`
    under `ipympl` still need measuring. No auto-reconnect after a
    dropped connection: "Reclaim feed" reconnects by hand. The
    browser live view (below) is the planned way to watch;
    `stream_view()` stays as the in-notebook option.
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
- **Recording a stream: what's left.** `ViewStream.record()` and
  `record_view()` write a view's frames (`.npz`, as sent, stride gaps
  left out) and a sidecar with the look by name, the command where the
  push log still matches, every state change and push while recording,
  and per-controller firmware, stride, gamma and limiter settings.
  Measured on the tree (WLED 16.0.1): 19 frames/s per controller, and
  about 85 KB for 5 seconds of both controllers, compressed. Remaining:
  - *Playback:* a recorded frame back as a `ViewCapture` to plot, and
    a recording played through the stream's figure.
  - *Long recordings* buffer every frame in memory until the end;
    write in chunks if recordings get long.
  - *Current draw:* the sidecar records the limiter's settings, not
    whether it was limiting. WLED's `info.leds.pwr` (estimated mA)
    arrives with every state push and could be kept alongside.
  - Not yet used in a notebook alongside an `ipympl` stream's redraws.
- **Browser live view.** A notebook cell is the wrong place to watch a
  view: matplotlib draws a fixed-size picture, `ipympl` sends every
  frame to the notebook as an image, zoom and pan are toolbar modes,
  and labels are fixed text over the dots. A local web page fixes all
  of these.
  - *Shape.* `await inst.serve_view(name=None, *, host="127.0.0.1",
    port=0, open_browser=True)` starts an aiohttp server on the
    kernel's event loop (aiohttp is already installed, as a dependency
    of `wled`) and opens a tab; the returned server's `stop()` closes
    it and its feeds. The server holds each controller's live feed once
    (the `LiveFeed`s `stream_view()` uses) and fans frames out to every
    open tab, so any number of tabs watch without fighting over WLED's
    one-feed-per-controller limit. A `stream_view()` in the same kernel
    should share those feeds rather than take them over.
  - *Wire format.* The view (strokes, runs, segment names and bounds,
    each controller's layout) as JSON when a tab connects and again on
    every state change WLED pushes (layout switch, segment edit); frames
    as binary messages, per controller: id, stride, RGB bytes (about
    1.5 KB per controller at stride 2, about 20 a second). The server
    checks each WebSocket's `Origin`.
  - *The page.* One static HTML file with plain JavaScript, shipped as
    package data, no build step. A header shows each controller's
    active layout, updated as WLED pushes changes, and says when a
    controller's live segments don't match the layout last applied (as
    `capture_view()`'s title does). A canvas of dots fitted to the window;
    wheel to zoom, drag to pan, double-click to fit. No labels by
    default: hovering shows the controller, LED, run, segment, effect,
    palette and RGB, and whether the LED was sampled or interpolated.
    Toggles for segment edges and names; per-controller frame rate and
    feed status, with Reclaim feed.
  - *Recording from the page.* Record and Stop, with a label and a
    destination folder; the page shows elapsed time, frame count and
    size while recording, and the recording's path once written. Needs
    two `record()` changes first: a destination per recording (today
    every recording goes under the installation's `recording_dir`),
    and open-ended recording (start now, stop later, instead of fixed
    `seconds`), which also wants the chunked writes listed under
    "Recording a stream". Because the page can make the server write
    files, destinations stay inside a root set in Python
    (`serve_view(recordings_root=...)`, defaulting to the recordings
    directory), and the page picks a folder under it; that limit holds
    when serving beyond `127.0.0.1` (a phone on the LAN).
  - *Stages,* each usable alone: (1) the viewer and recording, replacing
    `stream_view()` for real use; (2) binding in the page: click a line
    while its run chases, a slower chase on short runs (a 10-LED run at
    12 Hz is over in a few frames, which invites mis-clicks), and a
    prompt when one run lights two lines; replaces `bind_view()`'s
    matplotlib picker; (3) editing a view's strokes in place (drag
    ends, add, delete) instead of round-tripping an SVG; (4) recording
    playback with a scrubber.
  - *Several installations at once* (the tree and the house). The unit
    is one installation's page, served at its own path
    (`/view/house`, `/view/tree`); the trade-off is between giving each
    its own window and showing them together in one.
    - A window per installation: the page stays simple; the window
      manager arranges them (a tall tree and a wide house each fill
      their own window, or their own monitor); Record is unambiguous;
      one installation's stalled feed can't disturb the other's page.
      Costs: more windows, no single overview, and recording both at
      once means pressing Record twice, on two timelines.
    - One window for every active installation: one place to look, and
      a combined recording on one timeline becomes possible. Costs:
      tiling wastes space when shapes differ (or a switcher hides one
      at a time), every control has to say which installation it acts
      on, and the page has to find every server.
    - The deciding constraint is the process. An `Installation` lives in
      a kernel: the tree and the house loaded in one kernel share one
      server, and both options are easy. In two notebooks they're two
      servers on two ports, and one window needs discovery: each server
      registers itself (pid, port, installations) in
      `~/.wled_conductor/servers.json`, removes itself on `stop()`, and
      is pruned when its pid is gone. The page reads view and frames
      over WebSockets, which browsers allow across ports, so a page
      from one server can show another's installation. The registry
      also lets a second kernel's `serve_view()` of an installation
      that's already served refuse and link to the first, instead of
      taking over its feeds.
    - Plan: the per-installation page first (a window each works from
      day one); then the registry and an index page at `/` listing
      every served installation on this machine; then an "all" page
      that tiles the per-installation pages, as a thin layer over the
      same component.
  - *Stays:* `capture_view()`'s matplotlib plot (stills, the docs site)
    and `stream_view()` for watching inside a notebook.
  - *Tests:* the server, the wire format and the recording endpoints,
    with aiohttp's test client in pytest. Tests of the page itself in a
    browser are deferred. Docs: a section on the Live view guide, and
    `serve_view()` on the API page.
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
  the same machinery serves; how a sweep groups its recordings (a
  sweep directory with an index, probably, each sample a recording as
  today); how long a dwell a look needs (one that cycles over time,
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
