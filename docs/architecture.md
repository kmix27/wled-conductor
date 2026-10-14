> **Journal-fragment references below** (`wled-journal-*.md`) point to
> files that live in the "LED installations" Claude project on claude.ai,
> not in this repo — they're the pre-2026-09-11 session history/narrative
> archive. Don't `Read`/`Glob` for them locally; ask the user for a
> specific one if you genuinely need the "why" behind a decision below.

# wled_conductor — Architecture (current design, no session history)

> This doc holds the current-state design of `wled_conductor` — what exists,
> why it's shaped the way it is, and what's been learned empirically (real
> hardware quirks, firmware behavior, trade-offs accepted). It's written for
> a future session picking up work on this package, and doubles as source
> material for eventual open-source docs — so it favors decisions, gotchas,
> and trade-offs over restating exact code mechanics that drift as the
> package is edited. For the precise current signature of anything named
> here, read the source directly rather than trusting this doc's wording —
> it's a map and a rationale record, not a mirror of the code. Full
> step-by-step narrative (bugs found, false starts, alternatives rejected)
> lives in the linked journal fragments (see note above), not here.
>
> See `docs/roadmap.md` for the roadmap/backlog and open items, and this
> repo's `README.md`/`CLAUDE.md` for the project overview and local dev
> environment.
>
> **Editing convention:** this doc holds current state only. When a design
> changes, edit the relevant bullet directly — don't append a new dated
> "Update, DATE: ..." paragraph. Session narrative belongs in a git commit
> message now, not a journal fragment.

## Core design

### `models.py` — `Segment`/`State`/`Bus`/`Palette`/`DevicePalettes`

`Segment`/`State` are dataclasses mirroring WLED's JSON shapes, but each
tracks which fields were changed locally (`_updated`) so `.tocommand()`
emits only the diff — `Device.update()` never clobbers fields it doesn't
know about with a full-state PUT. `.from_json()` drops (and warns about)
any field the installed firmware sends that isn't modeled yet, instead of
raising — lets the package tolerate firmware/version drift across the
fleet. `State.from_json()` normalizes WLED's `-1` ("nothing active")
sentinel to `None` for `ps`/`pl` on the parse path only, so "not active"
and "field absent" are distinguishable. `Segment.bri/fx/sx/ix/pal` are
typed to allow the sentinel strings (`"~"`/`"~-"`/`"r"`) WLED itself
accepts for these fields. Comparing two segments is not a models.py
concern any more: the old `Segment._attr_equality()` (a bare `==`, no
callers) was removed 2026-09-10 in favor of `segment_diff.py` below.

`Bus` is a frozen, read-only mirror of one `GET /json/cfg` `hw.led.ins[]`
entry (GPIO pin, global start/len, color order) — the package never writes
bus config back, so no diff-tracking. Deliberately untouched by tagging:
tags are `wled_conductor`-only bookkeeping with no WLED wire-format meaning,
so they live on `Device`/`Installation`/the config, never on `Segment`.

**Version-aware palette id classification.** WLED's custom/built-in/usermod
id ranges shifted at firmware 16.0. The old code guessed by a hardcoded id
range, which was silently wrong on 5 of the user's 8 real fleet
controllers (pre-16 firmware). `_parse_wled_version()`/
`_classify_mutable_palette_ids()` now build the classification from
`info.cpalcount`/`umpalcount`/`ver`, mirroring `python-wled`'s own
algorithm — empirically confirmed 5/5 against real hardware, not just
plausible. Fully backward compatible when the optional `info`/`ptype`
params aren't passed.

**Distance-cache decomposition.** `DevicePalettes.build_distance_data()`
accepts an optional `cached_bb` block: any pair where *both* ids are
already-cached built-ins is skipped and reused; every pair touching a
mutable (custom/usermod) palette is still computed fresh, since only
built-in×built-in distances are stable over time. This split is what makes
`Device.build_distance_data()` (below) cheap on repeat calls. Both
`build_distance_data()` methods store their results rather than returning
them — read `palettes.distance_data`/`nearest()`/each palette's
`.neighbors`.

### `segment_diff.py` — structured segment/state diff (roadmap item 14)

What a difference between two segments *means* depends on the field, on
which context the two sides come from, and on what the running effect
and the segment's light capabilities make visible — so a diff is a list
of per-field records with verdicts, not a bool. Pure module (no I/O, no
`Device` import), built directly from the Phase 0 field audit (see
`docs/roadmap.md`'s item 14 for a pointer to that audit), which is its
spec — the `FIELD_RULES` table mirrors it row for row.

- **Three kinds** (`DiffKind`): `LAYOUT` (an authored layout entry vs a
  live segment, same device — structure and name only), `LIVE` (the
  same segment on the same device at two times — a geometry change is
  `BLOCK`), `LOOK` (two appearances; cross-device when the two contexts'
  identities differ — `fx` compared by effect name, built-in `pal` by id,
  custom `pal` `UNRESOLVED` until item 8). `Verdict`: `IGNORE` < `INFO` <
  `PER_DEVICE` < `UNRESOLVED` < `DRIFT` < `BLOCK`.
- **Records:** `FieldDiff(field, category, verdict, a, b, reason)` with
  normalized values, in a `SegmentDiff` (`.significant` — non-IGNORE, what
  summaries print; `.counted` — `PER_DEVICE` and above; `.equal`,
  `.worst`, `.blocked`, `.summary()`); IGNORE records stay in so "why
  wasn't X flagged" has an answer. **INFO rows never make two things
  unequal** (2026-09-11 decision): `SegmentDiff.equal`, `StateDiff.equal`
  and `LayoutDriftReport.matches` look only at counted rows — e.g. an
  overlay's `bm` on a pre-16 controller (which doesn't report `bm`) is
  shown as INFO but still matches; a transient `on` flip in a `LIVE` diff
  is shown but the segment is "equal". `diff_states()` → `StateDiff` for
  whole states (state-level look fields + per-id segment diffs + added/
  removed ids). Grouped by the audit's categories, deliberately not
  WLED's `differs()` groups (those answer "notify or not" and lump
  structural/transient/appearance together).
- **`DiffContext`** per side, from **one** `/json` response: version,
  LED count, matrix, name-length cap, effect metadata, palette
  classification, per-segment `lc` (`seg.lc` on 16+, else
  `info.leds.seglc` by position — present on every fleet version).
- **The fallback rule:** context may only *suppress* a difference when it
  positively says the field is dormant; missing context compares and
  says the relevance was unknown. Dormancy is checked before
  "not reported"/"unresolvable". An undeclared effect (empty fxdata) gets
  WLED's own UI fallback (speed/intensity, all colour slots, palette),
  via `parse_effect_metadata()`'s `declared` flag. When the effect itself
  changed, a param/palette/colour change the new effect uses is `INFO`
  ("changed along with the effect"), not hidden.
- **`layout_command_fields(name, seg)`** — the fields `set_layout()` sends
  for an entry (geometry, CFG name as `n`, every `STRUCTURAL_DEFAULTS`
  field with firmware defaults, 2D fields when set). Shared by
  `Device.stage_layout()`, the `LAYOUT` diff and the device-facts record,
  so none of them can disagree about what a layout means.
- **`layout_entries_changes(applied, entries)`** — what the next
  `set_layout()` would send differently from the last push: plain
  per-field equality of both sides' `layout_command_fields()` (both are
  exactly what `set_layout()` sends, so no firmware normalization),
  paired by id; returns per-entry DRIFT records plus entries added to /
  removed from the layout. Used for "CFG edited since applied".
- Also here: `compare_layout()`/`geometry_mismatches()` and
  `LayoutDriftReport` for `Installation.layout_drift()` (below).

### `device_state.py` — device facts (item 14 section B, batch A)

Which layout each controller was last pushed, and exactly what was sent —
the first fact that used to die with a Python session (inference from live
geometry is ambiguous for same-geometry layouts and blind after a reboot
without a boot preset). `DeviceStateStore`,
`~/.wled_conductor/device_state.json`, `"schema": 1`, keyed by
`DeviceIdentity.key`: per controller an `applied` record (`AppliedLayout`:
layout name, the pushed entries as `{"id", **layout_command_fields()}`, a
UTC timestamp, a 16-hex fingerprint) and a log of the last 20 pushes;
`ip`/`name` are last-seen metadata.

- **Written only after a successful push that applied a staged layout**
  (`Device.update()`), never on failure, never for appearance-only pushes;
  the appearance `inherit_appearance` seeds onto new ids is sent but not
  recorded (a layout is structure only). A store write failure only warns
  — the push already happened.
- **Re-read on every call, atomic read-modify-write** (unlike the older
  load-once stores), so two `Device`s/kernels recording pushes never
  overwrite each other's entries with a stale copy. Atomic writes and the
  schema check are shared helpers in `_jsonfile.py` (a newer schema is
  refused for reading and writing and the file left untouched).
- **Trust order:** the CFG is authoritative for everything authored; this
  store only describes what was pushed and when. It never modifies the
  CFG, device-side names never flow back, and nothing is ever pushed from
  it automatically.

### `config.py` — the installation config (item 14 section A's minimal model + section B batch B)

The CFG as an owned model instead of a dict read once and discarded:
`InstallationConfig` (controllers + unknown top-level keys + backing
file), `ControllerConfig` (`ip`, every authored layout, `maxseg`,
`enabled`, unknown keys preserved) and `LayoutEntry` (name, the
`Segment` exactly as authored, CFG-declared tags). `Installation.cfg`
keeps it after `create()`/`load()` — **including controllers that failed
to connect, `"enabled": false` ones, and layouts too big for `maxseg`**,
which is what lets saving never drop anything authored (`self.layouts`
stays the registered, fits-`maxseg` view).

- **File:** `~/.wled_conductor/installations/<name>.json` (`directory=`/
  `path=` override). `{"schema": 1, "controllers": {...}}` where
  `controllers` is the `create()` dict JSON-encoded; each layout entry is
  one flat object on one line (`{"name", "id", "start", "stop", ...,
  "tags": [...]}`, user decision). Hand-editable; unknown *entry* keys are
  an error naming `file: ctrl/layout[i]` (a typo can't silently become a
  missing field), unknown controller/top-level keys round-trip untouched.
  Names are plain file stems (no `..`, no leading `.`/`-`).
- **Tool writes** (`save()`, `save_cfg()`, `persist=True`): atomic; the
  version being replaced is copied first to
  `installations/.history/<name>/<UTC stamp>-NNN.json` (newest 20 kept);
  refused with `ConfigChangedOnDisk` if the backing file's content (sha256)
  changed since it was loaded or last written by this object — a hand edit
  is never clobbered — and with `FileExistsError` onto some other existing
  file; `overwrite=True` skips both (the replaced version still goes to
  history).
- **Offline import:** `InstallationConfig.from_dict(CFG).save(name)` —
  contacts nothing, so it also works for offline/disabled controllers.
- `to_python()` prints the model as a pasteable `create()` dict in the
  notebook's `(name, Segment(...), {tags})` style.

### `device.py` — `Device`

Wraps one controller via the `wled` PyPI client. `.create()` fetches
`/json`, `/json/fxdata`, and `/presets.json` one after another via
`_fetch_sequential()` (not concurrently — that was retired in favor of
one sequential connection per the 2026-08-27 fetch-strategy change).
`presets` (typed `State` objects, WLED's segment-bounds padding stripped)
is the primary attribute, mirroring how `state` is typed rather than raw;
`_raw_presets` keeps the raw dict for anything that needs it. `info`
stays an untyped dict.

**Real-hardware gotcha:** `illuminate_index`'s single-pixel override does
*not* auto-clear a previously-lit pixel — every boundary-location tool
(item 3) has to black out the prior index itself. Confirmed against real
hardware, not assumed from the WLED docs.

`snapshot()`/`restore()` capture and restore exact device state without
touching `state_history` — added specifically so the boundary-location
tools (`ruler_sweep`/`bisect_boundary`/`boundary_slider`) can leave the
undo stack untouched and hand back whatever was actually running, not
hard-coded black.

**Stale preset-load response, now fixed.** WLED's own POST response for a
`ps`/`pl` command is stale by firmware design — the response is serialized
*before* the preset's values are actually applied, not just delayed by
network timing. `update()` now detects `ps`/`pl` in the outgoing command
and forces a `status_update()` (a fresh `/json` re-fetch) afterward. This
is roadmap item 11.

`buses`/`fetch_buses()`/`bus_for_index()` resolve a global pixel index to
its physical bus (from `/json/cfg`) — this is the mapping
`BoundaryIndexStore` scopes records by, confirmed authoritative against
WLED's firmware source rather than inferred.

**`stage_layout()`/layout staging (roadmap item 9's foundation).**
Synchronous, no network I/O: snapshots the device's pre-stage segment
geometry, optimistically swaps in the target layout, and records a pending
prune range. `update()` appends explicit delete commands for ids in that
range at the next real push (confirmed safe via firmware source —
nonexistent-id deletes are silent no-ops) and rolls the snapshot back on
any POST failure. **This is the design that makes `Installation.
set_layout()`/`sync()` chainable and rollback-safe without ever needing a
live fetch first.** **Layout entries are structure only** (item 14 decision
3): every staged segment sends `segment_diff.layout_command_fields()` —
geometry, the CFG name as `n`, and `rev`/`mi`/`grp`/`spc`/`of`/`bm` (the
entry's value, else WLED's constructor default), plus 2D fields when set —
so nothing a previous preset or look left on a reused id leaks into the new
layout; any other field on an entry raises a `RuntimeWarning` instead of
being dropped silently.

**Which layout a device is on — two attributes, deliberately separate.**
`active_layout` is optimistic: set by `stage_layout(..., layout_name=)`
(`active_layout_source="set_layout"`) and rolled back with everything
else on a failed push — it's what `seg_idx` names resolve against.
`applied_layout` (a `device_state.AppliedLayout`) is confirmed: set only
after a successful push that applied a staged layout, and never describes
a staged-but-unsynced layout. `create()` seeds both from the device-facts
store (source `"stored"`, `applied_layout.source == "stored"`) —
report-only: nothing is pushed or staged, so `seg_idx` stays empty until
`set_layout()`.

**Read-only live access:** `fetch_live()` does a `GET /json` and returns
it without touching `self.state`/`self.info` (`status_update()` replaces
`self.state` wholesale, which would discard a staged-but-unsynced
layout); it runs the same truncated-response check as `create()`.
`diff_context(base)` builds a `DiffContext` from such a response.
`changes_since(snapshot=None)` is a `LIVE` state diff of a fresh fetch
against a `snapshot()`/`state_history` entry, or by default against the
local model — i.e. "what changed outside wled_conductor" (edits in the WLED
app); it refuses the default while a layout is staged but not synced.

**Tagging's device-local half:** `_normalize_named_entry()` accepts both
the 2-tuple `(name, Segment)` and a 3-tuple `(name, Segment, tags)`
layout entry. `named_tags` (the declared tags of the staged layout's
entries) is merged into `Installation.seg_tags` (below); a persisted
tag edit updates it too, so the next rebuild agrees with the file.

**Palette indexing (`PaletteIndexStore`, roadmap item 8).** Slow path
(`setup_palette_index()`) does a full `/json/palx` walk and records where
the first mutable id starts. Fast path (`update_palettes()`) skips that
network re-walk when the cache isn't stale — but, after a real design
correction, **always fully recomputes and repopulates every current
palette's neighbors (built-in and custom alike) on every call, not just
builtins from cache.** Deliberate trade-off: this spends real compute on
every connect past the first, in exchange for a `Device` that's never left
with a partially-populated cache a caller has to remember to refresh. The
top-N-only `bb_distance` caching this relies on is provably safe, not a
heuristic: a built-in ranked outside its own top-N among other built-ins
can never enter the merged top-N once mutables are added in, since
everything that would beat it is already in the cached set.

`ctrl_name`/`device_identity` give each `Device` a stable, mac/ip-based
identity (`DeviceIdentity`) — added because `SyncedPresetStore` (below)
needed something durable to key on instead of the mutable `ctrl_name`
config label; `DeviceStateStore` keys on it too.

**Custom-palette propagation — `write_custom_palette()`/
`custom_palette_base`/`custom_palette_max` (item 8, deterministic half,
built 2026-10-12).** The device-level primitives behind
`Installation.push_palette()`/`propagate_palette()` (below): writes a
specific custom-palette id via `POST /upload` to `/palette<N>.json`,
where `N = custom_palette_base - id` (200 on firmware 16.0.0+, 255
before — reuses `_is_v16_plus()`). `_post_upload()` is the raw-`aiohttp`
network seam (same rationale as `_fetch_palx_page()`: no file-upload
support in `python-wled`). Every write runs through
`palette_sync._ensure_terminal_stop()` first — confirmed against firmware
source (`fastled_slim.h`'s `loadDynamicGradientPalette()`): the parser
counts stops with `do {...} while (index != 255)` against a buffer
pre-filled white, so a palette missing an explicit 255 stop silently
fades its tail to white on the real device. `custom_palette_max` (10 on
ESP8266, 129 elsewhere, via `info.arch` — `const.h`'s hardcoded
per-platform `WLED_MAX_CUSTOM_PALETTES`) is what lets `push_palette()`
fail one undersized device without blocking the rest of the fleet.

**Cross-device custom-palette unification — the deterministic push is
built (above plus `push_palette()`/`propagate_palette()` below); the
fuzzy-match half stays designed, not built (item 8).** `Palette.
distance()`/`nearest()` above answer a different question
(segment-to-segment blend compatibility, 2 colors per pair) than
unification needs (whole-gradient shape identity, 255-point interpolated
comparison) — see `docs/project_archive_ref/palette-unification-
design-2026-09-13.md` (gitignored, local-only) for the full design and
open gaps (CIELAB distance metric, threshold calibration, union-find
clustering, interactive review) before *that* half is built. It's a
different problem than propagation: detecting that two independently
hand-created palettes happen to be near-duplicates, vs. deliberately
copying one known palette everywhere.

### `installation.py` — `Installation`

Owns several `Device`s and merges every device's named segments into one
flat `seg_idx` map, rebuilt whenever a layout is staged or `sync()` runs.
This is what makes cross-controller name-based addressing
(`installation.seg(seg_kwd="eave", bri=120)`) work in one call regardless
of which physical controller a segment lives on. `.create()` retries a
failing controller (`WLEDConnectionError` only, `retries=2` default),
builds a partial `Installation` from whatever came up, and records
failures on `.failed` — degraded-partial was chosen over fail-fast.

**Config shape: `named_segments` is always `{layout_name: [entries]}`.**
The old flat-list form was removed 2026-09-10 by user decision. A list
raises `TypeError` before any controller is contacted. `create()` never
pushes geometry — `set_layout(name).sync()` does. `create()` takes
`device_state_path=` (the device-facts store every `Device` shares,
`self.device_state`), accepts an `InstallationConfig`, keeps the parsed
config as `self.cfg`, and connects only enabled controllers;
`Installation.load(name)` is `create()` from
`~/.wled_conductor/installations/<name>.json`, `save_cfg(name)` file-backs a
dict-built installation, `print_cfg()` prints the owned model.

**Boundary tooling (item 3):** `mark_boundary()`/`get_boundaries()` etc.
are async (may need a device's bus config on first resolve).
`mark_uniform_boundary(ctrl, label, index)` marks the same bus-local index
on every bus, and `mark_bus_bounds()` marks each bus's first/last pixel —
both derive positions straight from `Device.buses`, never through a
segment's `.start`, so the result doesn't depend on the applied layout.
`mark_uniform_boundary()` validates `index` against every bus before
recording anything. **`bus_start`/`bus_end` are the only
labels ever marked automatically** (by `mark_bus_bounds()`); every other
label is manual, recorded per-installation via `mark_boundary()`/
`ruler_sweep()`/`bisect_boundary()` at the user's own discretion — a bus
with no manually-recorded interior markers resolves to one unnamed
placeholder region until the user marks more, which is expected, not a
gap to fix.

**Setup wizard (item 4), v1.** Reconstructs named segment configs from
recorded boundaries via a fencepost walk — the `"boundary"` pattern of
`generate_layouts()` (below), never pushed to a live device until
`set_layout()`. Every generated segment explicitly carries
`bm=0` — fixes a real bug where a segment previously touched by an
overlay-using layout could silently keep a stale non-zero blend mode,
since WLED only updates fields present in an outgoing diff. **Deferred,
not forgotten:** doesn't preserve an existing segment's other config when
regenerating over it.

**Overlay layouts (item 9), current shape — redesigned three times.**
`generate_layouts(ctrl_name=None, *, overlay_bm, patterns=None,
overwrite=False)` writes these into `Installation.cfg` and registers them
for `set_layout()` (the same `_put_layouts()` path as
`LayoutPlan.materialize()`; `save_cfg()` persists). An existing layout name
is refused without `overwrite=True`, checked before anything is written.
`_generate_basic_layout_records()` produces 5 fixed named patterns from
existing boundary data (plain per-bus segments, the fragmented wizard
geometry, and three overlay variants). Every primary segment carries
`bm=0`+`tags={"primary"}`; every overlay carries the caller's `overlay_bm`
+`tags={"overlay"}` — **tags are the actual fix** for a `seg_kwd`
substring collision between a region and its own overlay (e.g. both
matching `"trunk"`); `seg_tags=["overlay"]` disambiguates precisely.
`_drop_oversized_layouts()` filters out any layout exceeding a device's
`maxseg` before it's written or registered, with a `RuntimeWarning` naming
what was dropped.

**`layout_plan.py` — `LayoutPlan`, targeted layout authoring (item 14
section A).** The other direction from the wizard/generator above: those
are exhaustive (every recorded boundary becomes exactly one segment, at
maximum granularity); `Installation.layout_plan(ctrl_name)` (async — fetches
buses first if needed) returns a `LayoutPlan` for declaring one named
segment at a time between two arbitrary points in the controller's global
pixel-index space, merging or skipping as many recorded seams as the
layout's intent wants. A point is a literal `int` (no boundary data
needed — the hand-measured-with-a-tape-measure case), a recorded label
(needs `bus=`), or an explicit `(bus_index, label)` pair for a span
whose ends sit on different buses (cross-bus spans are ordinary
contiguous ranges — WLED's segment addressing is one flat global index
space per controller regardless of physical output count; confirmed by
the tree's own `"single"` layout already spanning all 8 buses). Real
non-contiguous composition (skip a physical gap) needs a `ledmap.json`
remap and is explicitly out of scope — see item 14 section G. `.segment()`
takes any `Segment` field as an override and an `overlay=True` helper
(adds a `"<name>_overlay"` sibling at the identical span, tagged
`{"overlay"}` against the primary's `{"primary"}`, same disambiguation
convention as `_generate_basic_layout_records()`). Entries get their
name's `stem_tags()` like generated ones. `.materialize(layout_name)`
writes the accumulated entries into the live `ControllerConfig` and
registers the layout (if it fits `maxseg`) so `set_layout()` sees it
immediately, in memory only — persisting is a separate, explicit
`save_cfg()` call, the same mutate/persist split `tag(..., persist=True)`
already uses.

**`layout_drift(ctrl_name=None, layout_name=None)` — read-only drift
report (item 14).** One fetch per controller; nothing pushed, local model
untouched. Picks the layout per controller: `layout_name` ("explicit"),
else the applied layout — this session ("active") or recorded by an
earlier one ("stored") — else every registered layout is diffed and the
geometry match with the fewest other counted differences is picked
("inferred", with an ambiguity note on ties; "unmatched" plus ranked
candidates if none fits). **Two separate questions when the chosen layout
is the applied one:** *device drift* — live vs what was applied
(`segments`/`missing`/`extra`, `reference="applied"`, `device_drift`) —
and *CFG edited since applied* (`cfg_changes`/`cfg_added`/`cfg_removed`,
`layout_in_cfg=False` when the layout was renamed/removed, `cfg_edited`).
With nothing recorded for it (inferred, or an explicit other layout) live
is compared with the CFG layout (`reference="cfg"`). `matches` = neither.
Entries pair with the live segment at their id via `LAYOUT` diffs; live
ids beyond the layout are `extra` (a `set_layout()` would delete them). A
renamed or cleared name is drift (the CFG wins on the next `set_layout()`).
An unreachable controller gets a report with `.error`; other exceptions
propagate. The return value is a `LayoutDriftReports` dict that prints
(and displays in a notebook) as every controller's `summary()`.

**`set_layout(layout_name, ctrl_name=None)` — synchronous, chainable, no
network I/O.** Validates only against already-cached `maxseg`, stages via
`Device.stage_layout()` (recording `active_layout` per controller), and
defers the actual push to the next `sync()` — multiple chained
`set_layout()` calls across controllers still resolve to one POST per
device; each successful push records the device facts.
`Installation.curr_layout` is still set too (installation-wide, used by
`sync_save(prepend_layout=...)`). **Trade-off accepted:** not idempotent
against live device state — every switch resends the full target geometry
(upserts + prune deletes) rather than diffing against what's actually
live, in exchange for single-round-trip chaining and never needing a live
fetch first. `sync()` waits for every controller to finish (success or
failure) via `gather(..., return_exceptions=True)` before rebuilding
`seg_idx` — a bare `gather()` inside `try/finally` could let the rebuild
run while another controller's rollback was still in flight. Multiple
simultaneous failures are reported via one `RuntimeWarning` naming each,
rather than the default `gather()` behavior of silently dropping all but
the first exception.

**Tagging (item 5).** `seg_tags`/`tag_idx` are rebuilt alongside `seg_idx`,
merging each device's `named_tags` by **set union, not overwrite** — so a
runtime `tag()` call survives the next rebuild. Because the merge is a
union, a plain `untag()` of a tag declared in the layout's own entries
only sticks until the next rebuild re-merges it. Query resolution
(`seg_kwd` substring AND/OR `seg_tags` membership, `tag_mode="any"/"all"`,
`where_tags`, `exclude_kwd`) is a pure additive layer on top of the
existing `seg_kwd` addressing — `Segment`/the WLED wire format are
untouched. **Persisted tags (item 14 batch B):** `tag()`/`untag()` take
`persist=True` and `add_tag_where(*tags, <seg() selectors>, persist=)`
bulk-tags (a selector is required); a persisted edit goes to the config
entry named that in the controller's **active layout only** (user
decision — the same name in other layouts is untouched), is all-or-nothing
(file-backed, on-disk guard and "has a config entry" checked before
anything changes; entries restored if the write fails; one write for all
of `add_tag_where()`'s matches), and then updates the registered layout
and the device's `named_tags` — which is what makes `untag(persist=True)`
permanent.

**Auto-tagging.** `config.stem_tags(name)` derives tags straight from a
segment name: every underscore-separated stem becomes its own tag
(`"t0_s2_upper_branch"` -> `{"t0", "s2", "upper", "branch"}`), and
specifically the `"s<N>"` string-index stem also contributes a parity tag
(`"even"`/`"odd"`) from its trailing digit run. Other
`<letters><digits>`-shaped stems — controller/house names like
`"t0"`/`"h1"` — become plain tags only; they never contribute parity,
since `s<N>` is the only stem whose digit run actually means "this
segment's string index" and letting the controller name's own trailing
digit leak into parity would mark every segment on that controller with
the same spurious tag. Stem tags are written into the config entry when
it's authored (`generate_layouts()`, `LayoutPlan`), not re-derived at
load. When the rules change, `InstallationConfig.rebuild_stem_tags()`
(offline) or `Installation.rebuild_stem_tags()` (also refreshes this
session's registered layouts and live tags) re-applies them to every
entry; existing tags are only ever supplemented, never dropped. Persist
with `save()`/`save_cfg()`.

**`sync_save()`/`sync_coverage()`/`clear_synced_store()` — presets (item
8).** Resolves a target preset id (explicit int, a range, or "lowest id
free across every targeted controller"), enforces WLED's 32-byte name cap,
and writes via the existing sync machinery. Every successful write is
recorded in a `SyncedPresetStore` (JSON-backed, mirrors
`BoundaryIndexStore`'s load/save-whole-file convention) keyed by preset id
+ `DeviceIdentity.key` — simpler than the palette dimension's content-hash
approach, since a preset id is directly the cross-device concept here.
`sync_coverage()` finds which current controllers have no record for a
given id (e.g. after adding a device); `ctrl_names` targets a backfill.
**Scoped out deliberately:** full automated cross-device content replay
(rebuilding the command that produced a preset, to extend it to a new
device) was judged real but "veering into Installation unification
territory" — the narrower `ctrl_names` backfill is the accepted
substitute.

**`push_palette()`/`propagate_palette()` — custom palettes, deterministic
half (item 8, built 2026-10-12).** `push_palette()` is the shared
primitive: writes identical gradient stops to every target at one shared
id, mirroring `sync_save()`'s role for presets but simpler, since each
device's write is a single atomic upload to a currently-*unoccupied* id
— there's no existing reference to repoint on failure, unlike the
deferred fuzzy-unify tool's id-swap case. Id placement, when not given
explicitly, is `min(custom_base - info["cpalcount"])` across targets —
the most-loaded target sets the ceiling, which guarantees the id is free
everywhere; a target this leaves a gap on (its own next-free id is
higher) still proceeds, with a `RuntimeWarning` naming the gap WLED will
backfill with gray placeholders. A target that's genuinely out of
custom-palette slots (`custom_palette_max`) fails *for that device only*,
with a blunt per-device reason naming the hardware as the cause — mirrors
`_drop_oversized_layouts()`'s existing shape for a device that can't fit
a layout. Every successful write is recorded in a `SyncedPaletteStore`
(`palette_sync.py`, byte-for-byte mirrors `SyncedPresetStore`). All
targets must share one `custom_palette_base` (pre-16 vs. 16+ firmware
can't share one meaningful numeric id); mixed-era installations raise
before writing anything. `propagate_palette()` is the ask-#1 front end —
a palette hand-created through WLED's own `/cpal.htm` UI isn't visible to
this session until refreshed, so it calls `update_palettes()` on the
source controller first, then pushes that exact content to the rest of
the installation *at the source's own id* by default (the point of
"propagate" is the same slot everywhere, not an unrelated auto-picked
one).

**`PaletteBuilder` (`palette_builder.py`) — custom palettes, authoring
half (item 8, built 2026-10-12).** The ask-#2 front end: this package's
own notebook mirror of `/cpal.htm`, built on `boundary_slider.py`'s
`BoundarySlider` shape (lazy `ipywidgets` import, `_ipython_display_`).
One `(IntSlider, Combobox)` row per gradient stop — the color picker
lists `named_colors.Colors` member names only, no raw RGB entry, per
explicit preference. `build_custom_palette_stops()` (`palette_sync.py`)
turns the rows into WLED's stop shape; `build_preview_strip()`
(`palette_builder.py`, no `matplotlib` dependency, kept separate so it's
testable without one) renders a linear-interpolation preview of *that
input* — deliberately not a replica of WLED's post-upload 16-anchor
`ColorFromPalette()` curve, since there's nothing to compare against yet
before the first upload. The "Push to installation" button calls
`push_palette()`, same as `propagate_palette()`'s ask-#1 path.

### Third-party client quirk worth remembering

The `wled` PyPI client itself (not this package) injects `data["v"]=True`
on every state-changing POST, so WLED always replies with full state.
Worth checking before assuming a stray field in a logged command is a
`wled_conductor` bug — it may be client-library injection. That "full
state" reply is specifically stale for `ps` loads (see the `Device.
update()` fix above); `post_state()` applies whatever the response says,
and the `status_update()` follow-up is what corrects for this case.
