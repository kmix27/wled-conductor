# Internals

How wled-conductor is built, and why it's built that way, for people
changing it. The user-facing explanation of the same ideas is in
[Concepts](concepts/index.md); this page covers mechanisms, invariants
and trade-offs. For exact signatures, read the source or the
[API reference](api/index.md).

## Module map

| Module | Holds |
|---|---|
| `installation.py` | `Installation`: the cross-controller namespace, selectors, layouts, presets, palettes |
| `device.py` | `Device`: one controller's typed state, setters, push, layout staging, palette indexing |
| `effects.py` | `Effect`/`EffectCatalog`: effect values, resolved per controller from its fxdata |
| `effect_defs.py` | Generated: a class per WLED effect, 0.14.0 to 16.0.1 (`scripts/gen_effect_defs.py`) |
| `palettes.py` | `Palette`/`PaletteCatalog`/`PaletteGradient`: palette values, resolved per controller; gradient stops, color-strip previews, the per-controller palette report (`report()`/`show()`) and its fix commands (`_palette_fix()`, also behind `Installation.seg()`'s custom-palette raise/warn) and blend distances |
| `palette_defs.py` | Generated: a value per WLED built-in palette, 0.14.0 to 16.0.1 (`scripts/gen_palette_defs.py`) |
| `models.py` | `Segment`, `State`, `Bus`: typed mirrors of WLED's JSON; palette id classification |
| `segment_diff.py` | Field-by-field diffs with verdicts; `layout_drift()` reports |
| `config.py` | `InstallationConfig`/`ControllerConfig`/`LayoutEntry`: the config model and file |
| `layout_plan.py` | `LayoutPlan`: segments declared by span endpoints |
| `device_state.py` | `DeviceStateStore`: applied layouts |
| `push_log.py` | `PushLog`/`PushRecord`: every installation push, with full resulting state |
| `boundary_finder.py` | `BoundaryIndexStore`, `DeviceIdentity`, `BusIdentity` |
| `runs.py` | `Run`: a named boundary-to-boundary LED range on one bus |
| `live_stream.py` | `LiveFeed` (one controller's long-lived feed), `ViewStream` (a view drawn live) |
| `view_server.py` | `ViewServer`: the browser live view (aiohttp app, WebSocket fan-out, the page) |
| `recording.py` | `Recording`: a stream's frames (`.npz`) and the look that produced them (JSON sidecar) |
| `live_view.py` | `View`/`Stroke` (a bound drawing), `Drawing` (unbound lines, SVG import), `ViewBinding` (binding logic), `ViewEdit` (editing a view's strokes: the draft, undo, steps), `LiveFrame` (one live-feed frame), `ViewCapture` (frames placed on a view; the plot) |
| `palette_index.py`, `palette_sync.py`, `preset_sync.py` | Palette cache and synced palette/preset records |
| `tag_query.py` | The `where_tags` parser |
| `colors.py`, `named_colors.py`, `xkcd_colors.py` | Colors, the `Colors` enum, survey data |
| `view_binder.py` | `ViewBinder`: binding with the lights on, no UI (the chase, idle stop, save); `BinderWidget`, its notebook UI |
| `boundary_slider.py`, `palette_builder.py` | Notebook widgets (lazy `ipywidgets` import) |
| `_async.py`, `_jsonfile.py` | Fan-out/sequential fetch helpers; atomic JSON writes and schema checks |

## Models

`Segment` and `State` are dataclasses that mirror WLED's JSON and track
which fields were changed locally (`_updated`), so `tocommand()` emits
only the diff. `Device.update()` never sends a full state that could
clobber fields this package doesn't know about.

`from_json()` drops any field it doesn't model, with a warning, rather
than raising, so a firmware update that adds a field degrades to a
warning instead of breaking connection. Unknown fields are kept on
`_unknown`. `State.from_json()` normalizes WLED's `-1` ("nothing
active") to `None` for `ps`/`pl` on the parse path, so "not active" and
"absent" stay distinguishable. `bri`/`fx`/`sx`/`ix`/`pal` accept WLED's
step and random sentinels (`"~"`, `"~-"`, `"r"`).

Each `Segment`/`State` field's docstring ends with a `Diff:` sentence
summarizing its `segment_diff` rule; the two must change together (see
the [docstring style](docstring-style.md)).

`Bus` is a frozen mirror of one `/json/cfg` `hw.led.ins[]` entry. The
package never writes bus config. Tags are package bookkeeping with no
wire meaning, so they live on `Device`/`Installation`/the config, never
on `Segment`.

**Palette id classification is version-aware.** Custom and usermod id
ranges differ before and after firmware 16.0.
`_parse_wled_version()`/`_classify_mutable_palette_ids()` build the
classification from `info.cpalcount`/`umpalcount`/`ver`, mirroring
`python-wled`'s algorithm. Without `info`, a version-blind id-range
guess is used.

**Palette distances are cached in halves.**
`PaletteCatalog.build_distance_data()` accepts a `cached_bb` block:
pairs where both ids are cached built-ins are reused; every pair
touching a custom or usermod palette is recomputed, since only built-in
pairs are stable. Caching only each built-in's top-N built-in
neighbors is exact, not a heuristic: a built-in outside its own top-N
among built-ins can't enter the merged top-N once mutables are added,
because everything that beats it is already cached. Results are stored
on the catalog (`distance_data`, `nearest()`, each gradient's
`neighbors`), not returned.

## Segment diff

A difference between two segments means different things depending on
the field, the context and the running effect, so a diff is a list of
per-field records with verdicts. `segment_diff.py` is pure: no I/O, no
`Device` import. `FIELD_RULES`/`STATE_RULES` hold the per-field rules.

- **Contexts** (`DiffKind`): `LAYOUT` (an authored entry vs a live
  segment; structure and name only), `LIVE` (one segment at two times;
  a geometry change is `BLOCK`), and `LOOK` (two appearances, possibly
  cross-device, where `fx` compares by effect name and custom `pal` by
  the device catalogs' `palette_identity`: a synced palette's name,
  else `UNRESOLVED`).
- **Verdicts**, increasing: `IGNORE` < `INFO` < `PER_DEVICE` <
  `UNRESOLVED` < `DRIFT` < `BLOCK`. `IGNORE` records stay in the diff so
  "why wasn't X flagged" has an answer. `INFO` rows never make two
  things unequal: `SegmentDiff.equal`, `StateDiff.equal` and
  `LayoutDriftReport.matches` look only at counted rows.
- **The fallback rule:** context may only suppress a difference when it
  positively says the field is dormant (effect metadata or `lc`).
  Missing context compares and says relevance is unknown. Dormancy is
  checked before "not reported"/"unresolvable". An undeclared effect
  gets WLED's own UI fallback. A color slot is also live when the
  effect uses a palette and the palette is one of the color-built ids
  2-5 (`PALETTE_COLOR_SLOTS`); fxdata doesn't declare that path. When the effect itself changed, a change
  to something the new effect uses is `INFO`.
- **`DiffContext`** is built from one `/json` response: version, LED
  count, matrix, name-length cap, effect metadata, palette
  classification, per-segment `lc` (`seg.lc` on 16+, else
  `info.leds.seglc` by position).
- **`layout_command_fields()`** defines what `set_layout()` sends for an
  entry. `Device.stage_layout()`, the `LAYOUT` diff and the
  applied-layout record all use it, so they can't disagree about what a
  layout means. `layout_entries_changes()` compares two of these
  directly, for "config edited since applied".
- The groupings are this package's own categories, not WLED's
  `differs()` groups, which answer "notify or not" and lump structural,
  transient and appearance fields together.

## Config

`InstallationConfig` is kept as `Installation.cfg` after
`create()`/`load()`, including disabled controllers, controllers that
failed to connect, and layouts too big for `maxseg`, so saving never
drops anything authored. `Installation.layouts` is the registered view
(fits `maxseg`).

- **File:** `{"schema": 1, "controllers": {...}}`, where `controllers`
  is the `create()` dict, JSON-encoded, each layout entry one flat object
  on one line. Unknown entry keys are an error naming
  `file: ctrl/layout[i]`; unknown controller and top-level keys
  round-trip. Names are plain file stems.
- **Writes** are atomic (`_jsonfile.atomic_write_text`). The replaced
  version is archived to `.history/<name>/` first (newest 20 kept). A
  write is refused with `ConfigChangedOnDisk` if the backing file's
  sha256 changed since load or last write, and with `FileExistsError`
  onto a different existing file; `overwrite=True` skips both.
- **Trust order:** the config is authoritative for everything authored.
  Device facts never modify it, and device-side names never flow back.

## Device facts

`DeviceStateStore` (`device_state.json`, schema 1) records, per
`DeviceIdentity.key`, the last applied layout (`AppliedLayout`: name, the
pushed entries as `{"id", **layout_command_fields()}`, a UTC timestamp,
a fingerprint) and a log of the last 20 pushes.

- Written only after a successful push that applied a staged layout,
  never on failure or for appearance-only pushes. The appearance that
  `inherit_appearance` seeds onto new ids is sent but not recorded. A
  store write failure only warns: the push already happened.
- Re-read on every call with an atomic read-modify-write, so two
  `Device`s or kernels recording pushes never overwrite each other with
  a stale copy. The other stores load once and write whole.

## Push log

`PushLog` (`push_log/<installation>/<day>.jsonl`, schema 1 per row)
appends one `PushRecord` per `Installation.sync()` that sent something
and per `revert()`: each successful controller's `DeviceIdentity.key`,
firmware version, active layout, the command (`post_history[0]`) and
`State.todict()` after the push, plus a one-line summary built at write
time from `EffectCatalog.from_segment()` and palette keys (so it reads
right even after firmware renumbers ids). `sync_save()` pushes through
`_sync(save=...)` so its row carries the preset id and name.

- Append-only JSON Lines, one file per local day; `read()` walks files
  newest first and stops once it has enough rows. Unreadable or newer-
  schema rows are skipped with a warning. A write failure only warns.
- `replay()` queues rather than pushes, so it chains into `sync()` or
  `sync_save()`. It checks every controller before staging anything,
  re-stages the logged layout when it's still registered (else queues
  logged geometry onto existing ids), then queues each segment's
  structural and appearance fields (`FIELD_RULES` minus geometry,
  `sel` and `set`) and the `STATE_RULES` look fields. `ps`/`pl` are never
  replayed: their resulting state is.
- Device-level pushes (`Device.update()`, the boundary tools) aren't
  logged: the log is for looks, not scratch writes.

## Device

`Device.create()` fetches `/json`, `/json/fxdata` and `/presets.json`
one after another on one connection (`_fetch_sequential()`), never
concurrently: overlapping requests overwhelm ESP8266 boards. A `/json`
response missing an expected top-level key (ESP8266 heap-pressure
truncation) raises `WLEDInvalidResponseError` right after the fetch,
which `Installation.create()`'s retry handles. `presets` is typed
(`State` objects, WLED's segment-bounds padding stripped); `_raw_presets`
keeps the raw dict.

**Effect classes.** `effect_defs.py` is generated by
`scripts/gen_effect_defs.py` from every stable release's
`wled00/FX.cpp` (cached in `scripts/wled_effect_sources.json`), with
each class described by the WLED docs' effects page (cached in
`scripts/wled_effect_descriptions.json`) and a Flags line (1D, 2D,
audio-reactive) read from the newest release's fxdata flags, in the
docs page's symbols. `--refresh` re-fetches both,
`--check` verifies, and a test compares the file with a fresh render. Effects are keyed across releases by their `FX_MODE_*`
constant; each becomes a frozen, keyword-only dataclass with the union
of its controls, and `Effects` declares every class so static checkers
know `inst.fx.Rainbow`'s signature. A control whose name changes
between releases must be classified in the generator as `RENAMED`
(one name, older labels in `EffectParam.formerly`) or `REDEFINED`
(both names kept, each with its release range); anything unclassified
stops the generator.

At runtime the live fxdata is authoritative. `Device.fx` is an
`Effects` catalog built on first use (`EffectCatalog.lazy()`) from the
device's parsed fxdata: each reported effect maps to its generated
class by name, or gets a runtime class (`_runtime_class()`) if
`effect_defs` doesn't know it, and keeps a `_LiveEffect` with the
controller's id and its own `EffectParam`s. It's a plain attribute,
not a property, because IPython's non-Jedi completer (what VS Code
notebooks use) won't evaluate a property. `_seg_kwargs()` runs every
update through `_resolve_values()`, which swaps an `Effect` under `fx`
for `seg_fields()` (and a `Palette` under `pal` for its id, below): each set parameter is matched by name, then by its
`formerly` names, against the controller's own controls and checked
there; a `defaults()` value fills every other effect slot (`sx` to
`o3`, declared or not) with what the controller's firmware loads on an
effect switch (`_LiveEffect.slot_defaults`: the fxdata default, else
`Segment::setMode()`'s fallback), because some effects read controls
they don't declare. `Installation.fx` merges the device catalogs (generated
classes shared, runtime classes merged by name). `seg()` expands on
every target before queueing on any, so a controller lacking the
effect leaves nothing half-queued.

**Palette values.** `palette_defs.py` is generated by
`scripts/gen_palette_defs.py` from every stable release's
`JSON_palette_names` (`wled00/FX_fcn.cpp`, cached in
`scripts/wled_palette_names.json`); `--refresh`/`--check` work as for
effects. A palette's id is its position in that list, so the generator
stops on any release that renames, removes or moves one: releases may
only append (16.0.0 appended Traffic Light). Palettes have no
parameters, so a value is a frozen `Palette(name, key, kind)` instance,
equal by `(kind, key)`, and `Palettes` declares each built-in as a typed
attribute. Gradient stops aren't generated: 16.0 changed most built-ins'
stops, and each controller's `/json/palx` is right for its own firmware.

`Device.palettes` is a `Palettes` catalog built eagerly by
`update_palettes()` (`PaletteCatalog.from_device()`): built-ins from the
`/json` names list (generated values where the name matches), customs
named from the `SyncedPaletteStore` by slot (`base - id`), else
`Custom<slot>`, and usermods `Usermod<id>`. Resolution is by key:
`id_of()` looks the value's key up on that controller. The slot is the
custom palette's firmware-independent identity (`/palette<slot>.json`
survives a 15→16 upgrade, while its id moves from 255-slot to 200-slot),
which is why the store is keyed by slot and a synced palette resolves
on mixed firmware. `Installation.palettes` is
`PaletteCatalog.merged()`: it re-merges whenever any device's catalog
object changes (compared by identity), since every `update_palettes()`
replaces it.

**Preset loads.** WLED serializes its reply to a `ps`/`pl` command
before applying the preset, so the reply is stale by design. `update()`
detects `ps`/`pl` in the outgoing command and follows with
`status_update()`.

**Layout staging.** `stage_layout()` is synchronous: it snapshots the
pre-stage geometry, swaps in the target layout, and records a prune
range. `update()` appends deletes (`stop=0`) for every id from the
layout's count up to `maxseg` at the next push (deleting a missing id is
a firmware no-op) and rolls the snapshot back on any POST failure. This
is what makes `set_layout()`/`sync()` chainable and rollback-safe
without a live read. Every staged segment sends
`layout_command_fields()`: geometry, the config name as `n`, and
`rev`/`mi`/`grp`/`spc`/`of`/`bm` (entry value, else WLED's constructor
default), plus 2D fields when set. WLED preserves `grp`/`spc`/`of`
across a range change, so resending them is what keeps a previous look
from leaking into a new layout. Appearance fields on an entry warn and
are ignored.

**Two layout attributes.** `active_layout` is optimistic: set when a
layout is staged, rolled back on failure, and what `named_seg_index`
resolves against. `applied_layout` is confirmed: set only after a
successful push that applied a staged layout. `Device.create()` seeds
both from the device-facts store (source `"stored"`).
`Installation._verify_stored_layouts()` then checks each against the
live segments `create()` just fetched: ids and bounds
(`geometry_mismatches()`) plus each segment's `n`, which `set_layout()`
always writes, so two layouts with the same bounds can't be confused.
Structural fields aren't checked, since `offsets()` changes `of` as part
of a look. A match loads `named_seg_index` and tags (source
`"verified"`) and sets `curr_layout` if every controller agrees; a
mismatch stays report-only, names empty, for `layout_drift()` to
explain. `_adopt_preset_layout()` sets all three (source `"preset"`)
without pushing anything, and records the layout like a push.

**Read-only access.** `fetch_live()` returns a `/json` response without
touching the model (`status_update()` replaces `state` wholesale, which
would discard a staged layout). `changes_since()` is a `LIVE` diff of a
fresh fetch against a snapshot, a `state_history` entry, or the model;
it refuses the model default while a layout is staged but unsynced.

**History.** `state_history` keeps the last 50 states, newest first.
`revert()` posts the diff to an earlier entry and records the result,
so reverting twice toggles back. `snapshot()`/`restore()` bypass history;
the boundary tools use them so their scratch work never lands on the
undo stack.

**Single-pixel overrides** (`illuminate_index()`) don't auto-clear a
previously lit pixel, so every boundary tool blacks out the prior index
itself.

**Palette indexing.** `setup_palette_index()` (slow path) walks every
`/json/palx` page and records where the first mutable id sits;
`update_palettes()` (fast path) skips the walk when the cache isn't
stale, but always recomputes every palette's neighbors, built-in and
custom, so a `Device` never has a half-populated cache. That spends
compute on each connect in exchange for never needing a manual refresh.

**Custom palette writes.** `write_custom_palette()` uploads
`/palette<N>.json` via `POST /upload` (`_post_upload()`, raw `aiohttp`,
since `python-wled` has no upload support), where
`N = custom_palette_base - id` (200 on 16.0+, 255 before). WLED reloads
custom palettes on that filename without a reboot. Every write runs
through `palette_sync._ensure_terminal_stop()`: WLED's gradient loader
counts stops until index 255 against a white-filled buffer, so a palette
without a 255 stop fades its tail to white. `custom_palette_max` (10 on
ESP8266, 129 elsewhere, from `info.arch`) lets `push_palette()` fail one
full device without blocking the rest.

`device_identity` (`DeviceIdentity`: MAC, else IP, plus the config
name) is the one construction path every store keys on.

## Installation

**Namespace.** Every connected device's `named_seg_index` merges into
`seg_idx` (`name -> {"cidx", "sidx"}`), rebuilt whenever a layout is
staged or `sync()` runs. `seg_tags`/`tag_idx` rebuild alongside it,
merging each device's declared tags by set union, so a runtime `tag()`
survives rebuilds and a non-persisted `untag()` of a declared tag
doesn't.

**Connecting.** `create()` connects controllers concurrently, retries
`WLEDConnectionError`/`WLEDInvalidResponseError` (`retries=2`), builds a
partial installation from whatever came up, and records failures on
`failed`. Any other exception propagates. Degraded-partial is preferred
over fail-fast because one dead controller shouldn't stop a show.
`create()` never pushes geometry.

**Selectors.** `_select_names()` narrows `seg_idx` with each given
filter, ANDed: `seg_kwd` (substring, or any of a list), `seg_tags` with
`tag_mode`, `where_tags` (parsed by `tag_query`), `exclude_kwd`. With no
filter, `seg_id` goes to each `Device._target_seg()`. Both meet in
`_per_ctrl_targets()`, which returns `{ctrl index: [ids]}` and is the
only resolver: `seg()` and its shorthands, `offsets()` and `select()`
all call it, so a preview can't disagree with a change. It checks every
`seg_id` against each controller's segments before returning, so a bad
id raises before any controller has anything queued.

**Layouts.** `set_layout()` validates only against cached `maxseg`,
stages via `Device.stage_layout()`, and defers the push to `sync()`;
chained calls across controllers still resolve to one POST per device.
The accepted trade-off is that it isn't idempotent against live state:
every switch resends full geometry. `generate_layouts()` and
`LayoutPlan.materialize()` both write through `_put_layouts()`, which
updates `cfg` and registers layouts that fit `maxseg`
(`_drop_oversized_layouts()` warns for the rest).

**Generated layouts.** `_generate_segment_records()` partitions each bus
into regions from `<stem>_start`/`<stem>_end` markers
(`_partition_bus_into_regions()`): each marker makes a cut on its own
side (a `_start` before its pixel, an `_end` after it), the bus ends are
always cuts, and each region takes the stems of the markers that are
its own, so regions never overlap. Segments are named
`<ctrl>_s<i>_<region>` with `<i>` in ascending bus `start` order. `_generate_basic_layout_records()` derives the five patterns from
that. Primaries carry `bm=0` and `{"primary"}`; overlays carry
`overlay_bm` and `{"overlay"}`, with each overlay's id right after what
it covers (ascending id is WLED's compositing order). Tags exist because
substring selection can't tell a region from its own overlay.

**Layout plans.** A `LayoutPlan` point is a literal global index, a
label resolved against `bus=`, or `(bus_index, label)`. Spans may cross
buses, since a controller's buses share one flat index space;
non-contiguous composition would need a `ledmap.json` remap and isn't
supported. `end` is exclusive.

**Sync.** `sync()` gathers every controller's `update()` with
`return_exceptions=True` and waits for all of them before rebuilding
`seg_idx`; a bare `gather()` in `try/finally` could rebuild while
another controller's rollback was still in flight. The first failure is
raised; the rest are reported in one `RuntimeWarning`.

**Messages.** Side-effect messages go to module loggers
(`logging.getLogger(__name__)`, all under `wled_conductor`), never to
`print()`: `Device.update()`'s command at `DEBUG`; `sync_save()`,
`push_palette()`, `bisect_boundary()` and `bind_view()` closing a
previous binder at `INFO`; `_fetch_sequential()`'s per-request
summaries at `log.TRACE` (5), below `DEBUG`, so the notebook default
shows what changed and not what was read. The package adds no handler
and sets no level until `show_log()`, which adds one
`_StdoutHandler` (bare `%(message)s`, written to whatever `sys.stdout`
is at emit time, since notebooks and pytest swap it) and sets the
`wled_conductor` logger's level; records still propagate, so an
application's own handlers see them too. Display methods (`show()`,
reports, `print_cfg()`, `ruler_sweep()`'s readout) and widget output
areas print, because printing is their job. Things the caller must
act on are `warnings`, not log records.

**Drift.** `layout_drift()` does one concurrent fetch per controller and
picks a layout per controller: explicit, else applied (`active` this
session, `stored` from an earlier one), else the registered layout with
the best geometry match (`inferred`, or `unmatched` with candidates).
Against the applied layout it answers two questions separately: device
drift (live vs pushed) and config edited since applied (pushed vs the
current config). Otherwise live is compared with the config layout.

**Tags.** `config.stem_tags()` derives tags from a name's stems, plus
`even`/`odd` from the `s<N>` stem only (a controller's trailing digit
says nothing about string index). Stem tags are written into entries
when authored, not re-derived at load; `rebuild_stem_tags()` re-applies
them, only ever adding. Persisted tag edits target the entry in the
controller's active layout only, are all-or-nothing (checked before
anything changes, restored if the write fails), and then update the
registered layout and the device's declared tags.

**Presets.** `sync_save()` resolves an id (explicit, a range, or lowest
free everywhere), enforces WLED's 32-byte name limit, pushes a staged
`ps`/`pl` first on its own, and writes through the normal sync path.
WLED writes a `psave` from its main loop after the POST returns, so
`Device.sync()` re-reads `/presets.json` until the saved id shows up
under the sent name (a few seconds at most); a stale read would make
the next range save pick the same id again.
Each write is recorded in `SyncedPresetStore`, keyed by preset id and
`DeviceIdentity.key`; `sync_coverage()` reads it. The file is shared
across installations, so the id pick, the diverged-name warning,
`sync_coverage()` and `clear_synced_store()` pass the installation's own
identity keys to filter it. Both synced stores re-read the file before
every write, since each `Installation` holds its own store object. With segment bounds,
each device's record also carries its `applied_layout` record, but only
if live geometry still matches it (else it warns and records none).
`sync()` notes which devices have a `ps` queued; after a successful
push, a device whose record carries a layout, and whose preset still has
the recorded name, adopts it. `curr_layout` follows only when every
loading device adopted the same layout. `pl` is never followed: a
playlist's steps aren't known.
`sync_save_playlist()` shares `sync_save()`'s target, id and name checks
and its warnings. It sends `psave` with `"o": true` and the `playlist`
object, which makes WLED save the request's playlist rather than the
live state (and start it), then checks each target's preset came back
as a playlist. Its store record has no layout. `sync_save()` refuses a
staged `playlist`, since without `o` WLED would save the live state
under the name.

**Custom palettes.** `push_palette()` writes one slot on every target,
each at its own id (`custom_palette_base - slot`), so pre-16 and 16+
targets mix. The slot defaults to the one the name already has (a
re-push replaces in place; refused if that slot holds another palette
on a target without the name), else `max(cpalcount)` across targets:
the busiest target sets it, and it's then free everywhere. A target
left with a gap gets a warning (WLED fills gaps with gray
placeholders). A target out of slots fails alone. Names that read as a
built-in or a `Custom<n>`/`Usermod<n>` key are refused, since they'd
collide in the catalogs. Each device's write is one atomic upload,
recorded in the store (moving the name off any other slot on that
device) before `update_palettes()` rebuilds its catalog with the name.
`propagate_palette()` refreshes the source controller's palettes first
(a palette made in WLED's editor is invisible until then), defaults to
the source's own slot, and records the source as synced too. `PaletteBuilder` builds stops from named colors
with `build_custom_palette_stops()` and previews them with
`build_preview_strip()`, a linear interpolation of the input rather
than WLED's own post-upload curve.

## Runs and the live view

**Runs.** `Installation.runs()` partitions each bus with
`_partition_bus_into_regions()`, the same function behind the
`"boundary"` layout, and wraps each region as a `Run`. Runs aren't
stored: they're recomputed from the boundary store on every call, so
re-marking a boundary changes them at once. Ids are
`<ctrl>.pin<gpio>.<stem>`, keyed on the bus's pins rather than its
position (which is how layouts number strings), so reordering outputs
in WLED doesn't rename them. A name repeated on one bus gets `_2`,
`_3`, ... in index order.

**Views.** A view is a list of strokes in `InstallationConfig.views`,
each bound to one run id; `View.from_json()` refuses a run bound twice.
A run's LEDs sit at the middle of equal shares of its stroke, so
strokes joined end to end keep even spacing. Nothing about a view
references segments: `capture_view()` reads the live segments at
capture time and places their labels and edge ticks by global index,
which assumes no ledmap (it warns when one is active).

**Binding.** `Drawing.from_svg()` flattens every straight piece of
`<line>`/`<polyline>`/`<polygon>`/`<rect>`/`<path>` (transforms composed
down the tree, `<defs>` skipped, y flipped) into a list of lines; curves
become chords. `ViewBinding` holds the state with no UI: runs in
`runs()` order (each bus from its data-in end), `bound` as
`{run_id: (line, start_end)}`, so a stroke's direction comes from which
end was clicked, not from how the line was drawn. `pick()` takes the
nearest free line within 5% of the drawing's size. `ViewBinder` drives
it with no UI: one chase task loops while `binding.current` isn't
`None`, reading the current run each frame, so binding moves the chase
with no restart; a run on another controller first releases the
previous one. Frames come from the time since the run was lit
(`_chase_colors()`: a `CHASE_PASS` pass, a `CHASE_REST` rest, the
first LED green), so a short run is as slow to cross as a long one, or
from `_cut_colors()` while `show_cut()` is set. The loop also ends once `idle_stop` seconds pass with no
binding change, leaving the binder paused until "Light run"
(`resume()`). Every binding change moves `step` on and calls the
binder's listeners; an action carrying an older `step` raises
`BindingChanged`, so a click can't land on the run after the one it was
meant for. Refusals (a taken line, no line near a click) raise to the
caller, which shows them where the action came from; `message` holds
only what the binder itself reports (idle stop, done, saved, a failed
chase, closed). `BinderWidget` is one UI over it: a listener that
redraws and refreshes its buttons. The installation holds the binder it
made last (`_binder`), and `bind_view()` awaits its `close()` (cancel,
release, refuse further actions) before anything else, so a widget
orphaned by a re-run cell can't keep a controller in realtime mode.

**Pointing at LEDs.** The chase uses UDP realtime (DNRGB, port 21324,
489 LEDs per packet), not segments: a realtime frame overrides the
output by global index whatever the segments and on/off state, changes
no state, and WLED drops it after the packet's timeout. So there's
nothing to snapshot or restore, and a crashed kernel leaves the lights
right within 2 seconds. `release_realtime()` sends timeout 0, which
ends it at once.

**Feeds.** A `LiveFeed` keeps one WebSocket per controller
(`Device._live_socket()`), storing the latest frame and the latest
pushed state; nothing polls `/json`. WLED gives its live feed to one
client at a time, so the installation owns the feeds
(`Installation._feeds`), one per controller, reference-counted:
`_acquire_feed()` opens one for its first user (or restarts one that
ended) and `_release_feed()` closes it when the last user gives it
back. Every `ViewStream` acquires in `start()` and releases once in
`stop()`, and recorders attach to whatever feeds their stream holds
(`LiveFeed._sinks`), so streams and recordings in one kernel never
fight over a controller. A sink that raises is logged once
(`logger.exception`) and kept; it can't end the feed. `capture_view()`
takes its next frame and latest state from an open feed
(`_feed_frame()`) instead of a one-off fetch, which would take the
feed away from its users.

**Streaming.** `ViewStream` renders on its own
timer, at most `fps` times a second, and only when a feed's frame or
state count moved. Stall detection is the stream's own
(`ViewStream.stall_after` against `LiveFeed.quiet_for`), since one
feed serves streams with different thresholds. The plot (`_ViewPlot`, shared with
`ViewCapture.plot()`, which also share `_figure_size()`, so both
figures take the view's shape) is drawn once; frames only call
`set_facecolor()` on the two dot collections, and labels and ticks are
redrawn only when a state push arrives. A feed with no frame for
`stall_after` seconds is reported, never reclaimed automatically,
since an open Peek would then trade the feed back and forth. Both
`capture_view()` and the stream name segments through
`Installation._live_layout()`: the applied layout's names, only while
the live segment ids and bounds still match what was applied.

**Serving.** `ViewServer` is a headless `ViewStream` (it acquires the
shared feeds the same way) plus an aiohttp app on the kernel's event
loop. It registers itself as a sink on every feed: `on_frame()`
encodes each frame once (`b"F"`, controller index, stride, the RGB
bytes as WLED sent them, so the page interpolates as
`LiveFrame.led_colors()` does) and posts it to every tab, and
`on_state()` (or a frame with a new stride) rebuilds the JSON view
message, posting it only when its text changed. The view message is
built from the same helpers the notebook uses: `_plot_bounds()` of
`_view_positions()` for the bounds, `Installation._live_layout()` for
layout and names, a frame-less `ViewCapture` for label positions and
edge ticks, and `look_of()` for effect and palette names. Each tab
(`_Tab`) keeps pending messages by key (the view, the status, one
frame per controller) with a sender task draining them, so a slow tab
(a phone on Wi-Fi) skips to the latest frame instead of building a
backlog, and nothing in a feed's receive loop ever awaits a tab. A
status task sends feed states and frame rates twice a second. A
middleware checks every request: `Host` must be an IP literal,
`localhost`, the listen address or the machine's name (defeats DNS
rebinding, where a hostile page's `Origin` would match its own
`Host`), and an `Origin`, when present, must be `http://<Host>`;
requests without one (not a browser) pass. `serve_view()` keeps the
server it made last (`Installation._server`) and stops it before
anything can raise; when the new server starts, the old one stops only
after, so the feeds' reference counts never reach zero in between, and
its tabs get a `closed` message naming the new page. With a fixed
`port` equal to the old server's, the old one stops first to free it.
`serve_view()` waits up to `FIRST_FRAME_TIMEOUT` for first frames and
then serves regardless, logging the controllers still without one; the
view message marks each controller's `frame` and `state`.

**Recording from the page.** `POST .../recording` starts one
`Recorder` (through the server's own stream, so it shares its feeds),
`POST .../recording/stop` writes it, `GET .../recording` lists the
root's folders (not recordings: directories with a sidecar or part
files are skipped) for the page's picker. One at a time per server,
under a lock, so two tabs can't race a start. `_destination()` refuses
anything absolute (POSIX or a Windows drive), any `..` or leading `~`,
NUL, and then compares fully resolved paths, so a symlink inside the
root that leads out is refused too (a race against a local process
swapping in a symlink after the check isn't defended). Progress (the
recorder's `elapsed`, `frames`, `size`) and the last written recording
ride on every status message, and a start or stop posts one at once.
Stopping the server stops its stream, which writes an open recording.

**The page.** `static/view.html` (package data, served with a CSP that
allows nothing but its own inline script and a WebSocket to its own
host) has no logic of its own beyond geometry and drawing: it places
LEDs with the same formula as `Stroke.positions()`, colors them with
the same interpolation as `LiveFrame.led_colors()`, and fits
`view.bounds` to the canvas with y up, as matplotlib does. Every
string from WLED (segment names) goes through `textContent` or canvas
text, never HTML. It redraws on `requestAnimationFrame` only when a
frame or the camera changed; hover is a linear nearest-LED scan in
screen space. Nothing in it is tested in a browser: the wire-format
tests cover what it receives. In binding mode it also draws the
drawing's lines from the binding message, a strip of the current run's
LEDs from the frames (the same interpolation), and the split slider;
a press that moves under 6 px is a click, sent in drawing coordinates
with the binding step. Picking a line, binding, undo and splitting all
happen in Python. In edit mode it draws a grid, the draft's lines and
their end handles, and does its own hit-testing, snapping (to other
lines' ends or the grid, Shift for 45°) and drag preview: a dragged
line's LEDs move with it from a local copy of the lines, and only the
finished drag is sent. Edits go out one at a time, each carrying the
step of the last answer, and presses wait while one is unanswered, so
an index never refers to a line list the server has moved past. Points
are rounded to a tenth of a screen pixel before they're sent.

**Binding in the page.** `bind_view()` (or `POST .../bind`) makes the
binder through `Installation._new_binder()`, which closes the previous
binder first, whatever UI showed it, and hands it to the running server
(`_bind()`), starting one when none runs (`_start_server()`: the first
view, or an empty one). The server listens to the binder: every change
resends the binding message and, since the page shows the binding
instead of a view, the view message built from `binding.view()` and
`binding.runs`, fitted to the whole drawing (`_bounds`). Switching
between watching and binding goes through `_show()`, which starts the
new `ViewStream` before stopping the old, so a controller both show
keeps its feed open, and drops pending frames numbered by the old
controller list. When the binder closes (End, a newer binder, the
server stopping), `_end_binding()` shows the saved view if the binder
saved one, else what was watched before (`_watching`); both run under
one lock, and a stale end (the binder already replaced) does nothing.
Every action endpoint takes the binding `step` it was made on;
`ViewBinder` refuses an old one (`BindingChanged`, 409), which is what
lets every tab act. Recording and binding refuse each other, since a
stream swap would end a recording. Each binding and edit gets a
`session` number in its message, since a new one's `step` starts at 0
again and the page drops answers older than the step it shows.

**Editing in the page.** `ViewEdit` holds the draft as `DraftLine`s
(a run, or `None` for a line with no run) over every connected
controller's runs, with snapshot undo/redo (each change pushes the
previous line list) and the same step check as binding
(`EditChanged`). The server keeps one (`editor`) and shows it like a
binding: `_start_editing()` switches the stream (via `_show()`) to the
draft's view, all of the runs, and `_edit_bounds()`, which follow the
draft (an empty one gets `EMPTY_BOUNDS`); the page refits only when
editing starts or on a double-click. `_save_edit()` writes
`cfg.views[name]` and the file, restoring the old view if the write
fails. `/edit/bind` hands the lines with no run to a `ViewBinder`
over the free runs, with the draft's strokes as `kept` (in
`ViewBinding.view()` and the page's runs via `_kept_runs`), and
remembers the draft in `_resume_edit`; when that binder closes,
`_end_binding()` calls `_resume_editing()`, which rebuilds the draft
from the binder's view and the lines still unbound, against the runs
as they are then (so an unsaved split drops out). A binding started
any other way drops the draft, logged. Editing refuses to start while
binding or recording, and recording and the page's binding form
refuse while editing. SVG comes only as text starting with
`<` (`Drawing.from_svg()` reads anything else as a path), and the
warnings from parsing and from `runs()` are caught around synchronous
cores (`_runs_now()`, `_view_runs_now()`), so the catch never spans an
await, then logged and returned. A split edits a copy of the bus's
labels (the run's own markers out, the two pieces' four in), recomputes
the runs from it (`_runs_now(boundaries=)`), and is refused unless
exactly the one run changed; the edits live in `ViewBinder._edits`
until `save()` writes them (`mark()`/`forget()`) before the view.

**Recording.** `ViewStream.record()` attaches a `_Recorder` to each
`LiveFeed` (`LiveFeed._sinks`), which hands it every frame and state
message as it arrives, so frames between redraws aren't missed; the
installation hands it every logged push (`Installation._recorders`,
from `_log_push()`). The gamma and limiter settings (`/json/cfg`'s
`light.gc` and `hw.led`) are fetched before the recorder attaches,
since a request in flight stops frames. The `fps` cap keeps a frame
when it falls due on a grid of `1/fps`, so arrival jitter can't push
the rate over the cap. Both forms go through one `Recorder`:
`start_recording()` creates the directory and attaches it, `record()`
sleeps and stops it (or `abort()`s it, deleting the directory, when
cancelled). Each controller's frames are appended to a raw
`frames_<ctrl>.part` file every `CHUNK_BYTES` (256 KiB); only arrival
times and state changes stay in memory. `stop()` assembles
`frames.npz` from the part files in a worker thread, writing each
`.npy` member's header (the frame count is known by then) and copying
the raw bytes into the deflated zip member a block at a time, so the
file is exactly what `np.savez_compressed()` would write, built
without holding the frames; the part files are then removed. The
sidecar is written last and atomically, so a directory with a sidecar
is complete. A failed chunk write is logged, stops the recorder
keeping frames (the feed itself carries on), and `stop()` raises it. Each
controller's start command is the newest of the last 50 push-log rows
naming its identity key, kept only when a `LOOK` diff of that row's
state against the starting state is equal. `Recording.push` is a
`PushRecord` of kind `"recording"`, so `replay()` takes it as is.
`canonical_look()` drops what doesn't render with the drift check's
own rules (`effect_relevance()`, `PALETTE_COLOR_SLOTS`, `lc`), keying
parameters by name so a hash survives slot moves between releases;
`look_hash` hashes each controller's canonical segments at the start.
Each folder of recordings has its own `index.jsonl`, append-only, of
the recordings directly in it, rebuilt from their sidecars when
missing, so `repeat` (a count within the folder) never reads every
sidecar. Keeping the index per folder rather than per installation
makes a folder self-contained: a sweep's folder is its own index to
resume from, and moving or deleting a folder can't leave rows pointing
elsewhere. `Installation._recordings_folder()` resolves `folder=`
(relative: under `<recording_dir>/<installation>/`).

**Capture.** `Device.fetch_live_frame()` opens `/ws`, sends
`{"lv": true}`, skips the JSON state message WLED sends first, and
takes the first binary message starting `b"L"`. The stride is
recomputed per frame as `round(led_count / pixels)`, since the
firmware's cap differs by build; LEDs between samples are interpolated
and flagged unsampled. Per controller, the frame and the `/json` read
run one after the other, never concurrently (see below). Labels use the
applied layout's names only when that layout was confirmed live
(`active_layout_source != "stored"`), else WLED's own `n`, else
`<ctrl> seg <id>`.

## Third-party behavior

The `wled` client library adds `"v": true` to every state-changing POST,
so WLED replies with full state. A stray `v` in a logged command comes
from there, not from this package.

WLED's live feed has one recipient: the last WebSocket client to send
`{"lv": true}` (an open Peek in the WLED app competes for it). A
live-feed request sent while an HTTP `/json` request to the same
controller is in flight gets no frame, so `capture_view()` never
overlaps the two. Stock
builds don't serve `/json/live` (`WLED_ENABLE_JSONLIVE`), which is why
the WebSocket is the source.

A UDP realtime frame (DNRGB) lights LEDs by global index regardless of
segments and of `on`, shows in the live feed, leaves `/json/state`
unchanged (`lor` stays 0; `info.live` is true with `lm` `"UDP"`), and
is dropped after its timeout byte's seconds, after which WLED shows
exactly what it showed before. A frame with timeout 0 ends realtime at
once.

On the same WebSocket, WLED pushes the full `{"state", "info"}` on
connect and again within about a second of every state change, and
streams live frames at about 19 a second for as long as the client
stays connected. When a second client sends `{"lv": true}`, the first
gets no more frames, even after the second disconnects, until it asks
again.
