> **Journal-fragment references below** (`wled-journal-*.md`) are the
> pre-2026-09-11 session history/narrative archive, sourced from the "LED
> installations" Claude project on claude.ai. As of 2026-09-11 the user
> can drop specific fragments into `docs/project_archive_ref/`
> (gitignored, local-only, read-only reference — not tracked, not part of
> current-state docs) on request. If a referenced fragment isn't there,
> ask the user for it by name (or by description if the name's unknown)
> rather than guessing at its contents.

# wled_control — Roadmap, Backlog & Open Items (current state, no session history)

> This doc holds the current-state roadmap/backlog and open items for
> `wled_control`. See `docs/architecture.md` for the current design/
> decisions, and this repo's `CLAUDE.md`/`README.md` for the project
> overview and local dev environment. Per-item entries here are
> deliberately short — the full story (bugs found, alternatives tried,
> real-hardware findings) lives in the linked journal fragments (see note
> above); this doc tracks status, not narrative.
>
> **Editing convention:** this doc holds current state only. When an item's
> status changes, edit that item's own bullet directly — don't append a new
> dated "Update, DATE: ..." paragraph. Session narrative belongs in a git
> commit message now. Code built for any item below is documented per
> `docs/docstring-style.md`.

## What was deliberately left out of the initial pass

Scoped to the core framework only, per the user's choice:

- `HOUSE`/`TREE` named-segment configs (IPs, segment boundaries) were
  **not** migrated into the package — and won't be: config is
  user/installation data, not package code. Item 14 section B gives it a
  home: one JSON file per installation under
  `~/.wled_control/installations/` (`Installation.load(name)`), with
  `"enabled": false` for the inactive `h0`/`h1` house entries and the
  `h2` AIO stand-in. Built and applied 2026-09-11; draft `tree.json`/
  `lamp.json` were generated from the notebook for the user to copy in
  (see Open Items).
- No example/usage scripts were built.
- The static effect/palette reference lookups (`eff_ref.tsv`, `pal_ref.tsv`
  from `wled_2.ipynb`) were not carried over.

## Open-sourcing prep

Intent stated to eventually open-source `wled_control`. First pass
(2026-08-13) scrubbed real IPs (→ RFC 5737 documentation range),
tree/house/hardware-brand framing, and real segment names from
docstrings/README/tests/example configs — narrowly scoped to "remove
references to my specific install," not a full OSS-readiness pass, and
**due for a re-run** since code added after 2026-08-13 hasn't been
re-swept. The 2026-09-11 docstring pass brought every `src/` docstring to
Google style for MkDocs + mkdocstrings and removed journal/roadmap/date
references from them, but it wasn't an install-name sweep and didn't
touch `tests/` or `README.md`. Still open before an actual release:
LICENSE, CI, CONTRIBUTING, an MkDocs site (handler config in
`docs/docstring-style.md`), publish-name decision (availability
unchecked). Keeping installation configs in `~/.wled_control/` (item 14
section B) rather than the repo is part of this.

## Roadmap / backlog: future functionality

Roughly in dependency order (earlier items unblock or simplify later ones).

1. **Enumerate presets — done.** `/presets.json` fetched in
   `Device.create()`; parsed into typed `State` objects with WLED's
   segment-bounds padding stripped.
2. **Missing/unreachable device handling — done.** `Installation.create()`
   retries `WLEDConnectionError` (default 2×, 2s apart), builds a partial
   `Installation` from whatever came up, records failures on `.failed`.
   **Known gap:** retry scope is narrower than transient failures actually
   seen — the ESP8266 total-failure case needed a separate fix in the
   fetch strategy's buffer-contention handling (item 8, palette bullet).
3. **Segment-boundary location tooling — done.** `BoundaryIndexStore` keyed
   on hardware identity + physical bus/GPIO (not segment id, which is
   mutable); `ruler_sweep()`/`bisect_boundary()`/`boundary_slider()`/
   `mark_boundary()`/`get_boundaries()`. See `docs/architecture.md` for the
   design (`mark_uniform_boundary()` and `mark_bus_bounds()` both resolve
   through bus geometry, not segments). `bus_start`/`bus_end` are
   the only labels marked automatically; interior markers are always
   manual, per-installation, at the user's discretion — `t0`/`t1` already
   have several (`trunk_end`, `mid_branch_start`/`end`,
   `upper_branch_start`) recorded on real hardware.
4. **Setup wizard — v1 done.** Reconstructs named segment configs from
   recorded boundaries; `generate_layouts()` writes them straight into
   the config (`save_cfg()` persists), never touching a live device until
   `set_layout()`. Verified against real `t0` data (24 segments, 8×3).
   Entries carry the stem/parity auto-tags; see `docs/architecture.md`.
   **Deferred:** regenerating replaces a layout wholesale
   (`overwrite=True`); per-entry edits aren't merged.
   **Known expressiveness gap (feeds item 14):** the 5 fixed patterns can
   fragment a bus into regions or leave it whole, but can't compose an
   arbitrary subset of regions into one unified named segment — the
   user's real config hand-codes `"single"`/`"split"`/`"split_overlay"`
   layouts to work around this.
5. **Formal segment tagging — done, expanded 2026-09-10, persistable
   2026-09-11.** Additive layer on top of `seg_kwd` addressing, not a
   replacement. Every name stem plus `"even"`/`"odd"` parity is
   auto-tagged when an entry is authored (`config.stem_tags()`, used by
   `generate_layouts()` and `LayoutPlan`), and `rebuild_stem_tags()`
   (on `InstallationConfig` or `Installation`) retroactively adds them to
   an existing config. Item 14 batch B adds `tag()`/`untag()`'s `persist=True`
   and `add_tag_where()` (bulk tagging with `seg()`'s selectors), which
   write to the config file entry in the controller's active layout;
   `untag(persist=True)` ends the "declared tag re-merges on the next
   rebuild" limitation. See `docs/architecture.md` and item 9 below.
6. **Dynamically generated effect classes — designed, not built.**
   `dataclasses.make_dataclass` per effect, fields from `/json/fxdata`,
   generated per-`Device` (firmware differences make ids non-portable
   across controllers — proven with specific ids: 77/151/161 are
   different effects on 0.14.4 vs 16.0.1). Open: identifier-sanitizing
   convention for names like "2D Firenoise." Note: an effect with an
   empty fxdata string is *undeclared* (UI shows a default control set),
   not control-less — `parse_effect_metadata()` now flags this. Intended
   to be selector-aware, which would make `Installation.eff()` (now a
   thin `seg(fx=...)` shorthand) unnecessary.
7. **Parameter sweep helpers — not started.** Natural fit after item 6.
   Open question, deferred by the user: fixed dwell time vs.
   wait-for-advance vs. a live widget slider.
8. **Installation-level unification — a distinct dimension per resource
   type, not one monolithic problem. Item 14 below (config data model
   refactor) is this item's generalization** — a proposed shared
   substrate all four sub-dimensions below are separately reaching for;
   see item 14 for the full framing. Each dimension's own status:
     - **Palettes.** Local-caching layer (`PaletteIndexStore`) built and
       refined from real-use feedback — see `docs/architecture.md` for the
       current contract. **Deterministic propagation done, 2026-10-12:**
       `Installation.push_palette()` (the shared primitive, mirrors
       `sync_save()`), `propagate_palette()` (push a palette hand-created
       through WLED's own `/cpal.htm` UI to the rest of the installation,
       at its own id by default), and `palette_builder()`/`PaletteBuilder`
       (a notebook `/cpal.htm` mirror — named-color stops, slider
       positions, live preview, pushes the same way) — see
       `docs/architecture.md`. Scoped deliberately to the case where the
       source palette is already known and the copy is deliberate; no
       fuzzy matching involved.
       **Still open: cross-device *identity* for near-duplicate custom
       palettes that were independently hand-created** on different
       devices — a different problem (detecting an accidental duplicate)
       from propagation (deliberately copying a known one). Not
       content-hash matching (float/rounding noise across independently-
       edited customs means "same" is fuzzy), but an interactive
       unification tool: CIELAB distance over each palette's 16 quantized
       anchor colors (the same 16 colors `/json/palx` already reports —
       see below), RMS-aggregate, threshold. User confirms which
       candidates really match (grouped via union-find for >2
       controllers), then those palettes are made byte-identical at a
       shared id across devices — including automatically repointing
       everything the id-swap touches (segments/layouts/presets), unlike
       `push_palette()`'s simpler case (always writes to a currently-
       unoccupied id, nothing to repoint). Design settled 2026-09-13, not
       yet built: `docs/project_archive_ref/palette-unification-
       design-2026-09-13.md` (gitignored, local-only — ask for it by name
       if it's ever missing). **Both former blocking research items are
       now confirmed against firmware source** (2026-09-13, against a
       local firmware checkout, same commit as
       `wled-json-api-firmware-ref.md`): custom-palette id targeting on
       write is real and simple (`/paletteN.json`'s filename encodes the
       id, via a standard `POST /upload` multipart write, live reload, no
       reboot — now built, see above), and the interpolation-fidelity
       question turned out to be moot for comparison purposes (WLED
       itself only ever reports a custom palette's already-quantized 16
       anchor colors over `/json/palx` — there's no richer "original"
       gradient this package could compare against even if it wanted
       to). That research pass also surfaced new must-handle findings not
       in the original design: a required index-255 terminator stop on
       every palette write (its absence silently fades the tail to
       white — handled by `push_palette()`/`write_custom_palette()`
       already), an ESP8266 10-slot custom-palette cap vs. ESP32's 129
       (handled: `push_palette()` fails just that device, see
       `docs/architecture.md`), a 20-slot gap cutoff on placement
       (`push_palette()` sidesteps it by always placing compactly, never
       far from a target's existing block), and gray placeholder-gap
       palettes that could false-positive as unification candidates
       (**still open** — only matters for the fuzzy-match scan, not for
       propagation, since propagation never searches for near-duplicates).
       The segment diff reports cross-device custom palettes as
       `UNRESOLVED` and has a `DiffContext.palette_identity` hook waiting
       for the fuzzy-match tool. Built-in ids 0–70 are confirmed identical
       across the fleet's firmware (item 14 Phase 0). Baseline-compat
       prereqs (ESP8266 support, version-aware
       classification) resolved and reconfirmed 5/5 on real hardware.
     - **Presets.** First implementation done: `sync_save()`/
       `sync_coverage()`/`clear_synced_store()` (see `docs/architecture.md`),
       with dedicated test coverage in `tests/test_preset_sync.py`.
       Simpler identity than palettes — keyed on preset id, not
       content-hash. **Still open:** no actual content-diff drift
       detection (only checks the synced-store's own records) — the
       segment diff's `LOOK` kind is the building block for it now;
       automated cross-device content replay explicitly scoped out in
       favor of the narrower `ctrl_names` backfill (item 14 D/E).
     - **Segments.** Done as field-by-field comparison:
       `segment_diff.py` (2026-09-10) replaces `_attr_equality()` — see
       item 14. Cross-device segment *identity* (which segment on t2 is
       "the trunk") is item 14 section D.
     - **Boundary-index.** Fully resolved — keyed on `DeviceIdentity`+
       `BusIdentity`, not `ctrl_name`/`seg_id`. Worth eventually unifying
       segments/presets under the same identity scheme (see item 14).
9. **Overlay effects with blending — done, redesigned three times.** See
   `docs/architecture.md` for the current shape.
10. **Cross-controller effect timebase sync — not started.** Prior
    research: WLED's `tb` field, UDP sync groups (see journal archive).
11. **Correct state refresh after preset/playlist loads — done.** Fix
    applied directly to the live repo (see `docs/architecture.md`,
    `Device.update()`). Remaining empirical verification: see Open Items.
12. **Layout short names + named_segments defaults refactor — designed,
    not built. Superseded by item 14** for the defaults-refactor half
    ("Idea 2"); the short-names half ("Idea 1") is still independently
    shippable and small.
13. **`where_tags` segment-targeting DSL — done, built and applied
    2026-09-10.** A small boolean expression over a segment's tags
    (`"(trunk | branch) & even & !overlay"`, `&`/`|`/`!`/parens,
    precedence matching Python's own `not`/`and`/`or`) alongside today's
    flat `seg_tags`/`tag_mode="any"/"all"` (kept, not deprecated) for
    anything needing OR/NOT/nested logic. `src/wled_control/tag_query.py`,
    wired into `Installation._resolve_selector()` and `seg()`/`eff()`/
    `pal()`/`speed()` via `where_tags`/`exclude_kwd` parameters; `seg_kwd`
    also accepts a list. Deliberately independent of item 14 — only reads
    `name → tags` (`add_tag_where()` reuses the same selectors).
14. **Config data model refactor — Phase 0, section B, and section A's
    targeted-authoring builder done and applied (B: 2026-09-11; A's
    builder: 2026-09-11).** The CFG used to be four disconnected things
    sharing one name (the pasted dict, what `create()` parsed and then
    discarded, the derived `seg_idx`/`seg_tags` caches, and the
    disconnected `print_*` generators) with no single canonical owner —
    which is why `add_tag_where()` had nowhere real to write to, why
    new-device onboarding with synced presets has no defined path (item 8,
    presets), why item 4's wizard can't compose multiple boundary regions
    into one segment, and why item 12's defaults refactor has nowhere to
    live. This is item 8's generalization. Full brief:
    `docs/project_archive_ref/wled-journal-2026-09-10-config-model-
    refactor-roadmap.md` (gitignored, local-only — ask for it by name if
    it's ever missing).
    - **Phase 0:** every `Segment`/`State` field classified from firmware
      source (0.14.0/0.14.4/0.15.0/16.0.1) with a verdict per context
      (layout / look / live), plus four decisions (three contexts; state
      `bri` = look, segment `bri` = per-location tuning; layouts are
      structure only; name drift warns and the CFG wins). This is the
      diff's spec — since the 2026-09-11 docstring pass, each
      `Segment`/`State` field's docstring ends with a `Diff:` line
      summarizing its row; change the audit, `FIELD_RULES`/`STATE_RULES`
      and those docstrings together.
    - **Built 2026-09-10:** list-form `named_segments` removed — dict form
      `{layout_name: [entries]}` is the only config shape (user
      decision); `segment_diff.py` (per-field records, `LAYOUT`/`LOOK`/
      `LIVE`, effect-metadata and `lc` gating, cross-device `fx` by name
      and palette identity with `UNRESOLVED`); consumers
      `Installation.layout_drift()` and `Device.changes_since()`.
    - **Section B batch A — device facts, applied 2026-09-11:**
      `device_state.py`/`DeviceStateStore` — see `docs/architecture.md`.
    - **Section B batch B — config files, applied 2026-09-11:**
      `config.py` — `InstallationConfig`/`ControllerConfig`/`LayoutEntry`,
      `Installation.load()`/`save_cfg()`/`print_cfg()`, `persist=True`
      tags, `add_tag_where()` — see `docs/architecture.md`.
    - **Section A, targeted-authoring builder — applied 2026-09-11:**
      `layout_plan.py`/`LayoutPlan`, `Installation.layout_plan(ctrl_name)`
      — declare one named segment at a time between two arbitrary points
      (literal index, recorded label, or cross-bus `(bus_index, label)`)
      in a controller's pixel space, `overlay=True` helper,
      `.materialize()` writes into the in-memory `ControllerConfig` (a
      separate `save_cfg()` persists). This is the real requirement the
      brief's "composite-region gap" turned out to be, confirmed against
      the house's real (pre-this-package, about-to-be-redone) config and
      the tree's real `boundary_indices.json`: not non-adjacent
      composition (needs a `ledmap.json` remap — confirmed out of scope,
      section G, "explicitly last, if ever") but merging/skipping
      *adjacent* recorded seams under one name, exactly like `tree.json`'s
      hand-coded `branch` layout already merges `mid_branch`+`upper_branch`
      into one segment. `LayoutEntry`/`Segment` needed no shape change —
      only the authoring layer was missing. See `docs/architecture.md`.
    - **Section A, generator side:** `generate_layouts()` now writes into
      the owned config like `LayoutPlan.materialize()` (both go through
      `Installation._put_layouts()`, which also registers the layout), and
      the standalone `print_*` config printers are gone — `print_cfg()`
      is the only printer. The generator still only produces exhaustive,
      one-region-per-segment output; `LayoutPlan` is additive, not a
      replacement.
    - **Real-hardware check of the builder — done 2026-10-11** (see Open
      Items: `layout_drift()`/`changes_since()`, 22/22 checks against
      `t0`/`t1`). The user still needs to copy the drafted `lamp.json`
      into `~/.wled_control/installations/` (blocked on the off-by-one
      decision, see Open Items) and decide on `tree.json`'s heavier use.
      The house configs' full `LayoutPlan` redo is tabled — waiting on the
      user's own hardware work on that side — so it's not a live next
      step. With both the pre-16 check and the house redo tabled (see
      Open Items), the active next thread was item 8's cross-device
      custom-palette identity; the deterministic propagation half of that
      (`push_palette()`/`propagate_palette()`/`PaletteBuilder`) is now
      done (2026-10-12, see that item's bullet above and
      `docs/architecture.md`) rather than sections C/D/E here, which
      remain not-started per the brief's own sequencing.

**Suggested order:** 1→2→3→4(v1)→5 done → 6 → 7 (once the dwell-strategy
question is answered) → **8: palette caching done, presets done,
deterministic custom-palette propagation done (2026-10-12); the
fuzzy-match cross-device identity tool is what's left**, and needs a
real-hardware noise-floor measurement before a threshold even exists
(design settled, not yet built) → 9 done → 10 → 11 done (pending the empirical
timing check in Open Items) → 12 (Idea 1 only, if shipped standalone) →
13 (`where_tags`, done) → 14 (Phase 0, diff, section B, section A's
builder done; the wizard/generator side of A and sections C/D/E are
tabled behind item 8, not next). **Pre-16 firmware verification and the
house config redo are both tabled** — see Open Items for why.

## Open items / natural next steps

- **`tree.json` copied into `~/.wled_control/installations/` and in light
  use** (referenced from `scratch.ipynb`; not exercised heavily yet).
  **`lamp.json` not yet copied over** — still just drafted. Lamp CFG, for
  the user to decide: `columns` ends at 84 while `single`/`split` end at
  83 (possible off-by-one), and `split`'s `n=` values differ from its CFG
  names, so `set_layout("split")` warns each time. The scratch notebook's
  `TREE`/`TREE_UNNAMED` cells are still list-form and raise; wrap each as
  `{"<layout_name>": [...]}` (the list-form converter was removed with the
  other `print_*` printers).
- **House config (`h0`/`h1`/`h2`) — tabled, waiting on the user's own
  hardware work on the house side.** Isn't in `scratch.ipynb`; would come
  from the `wled_2.ipynb`-era `HOUSE` dict, with `"enabled": false`, but
  per item 14's "Next" note below it needs a full `LayoutPlan` redo
  against real boundary data once that hardware is finished, not a
  straight port of the old hand-typed dict. Not a live next step until
  the user says the hardware side is done.
- **Real-hardware check of `layout_drift()`/`changes_since()` and the
  device-facts store — done 2026-10-11, 22/22 checks passed** (`t0`/`t1`,
  via `notebooks/item14_drift_walkthrough_cell.py`): layout apply/drift,
  outside-the-app edits (rev, rename, palette, dormant param, geometry
  with WLED's name-clear-on-resize behavior), re-apply recovery,
  device-state persistence across a fresh session, explicit non-live-
  layout comparison, staged-but-unsynced reporting, and cross-device LOOK
  diff all confirmed. **Pre-16 check tabled, likely moot:** no `bm ...
  [info]` rows appeared, so this only exercised the 16.x path. The user
  plans to upgrade every controller to 16+ rather than keep supporting
  pre-16 firmware, so a dedicated pre-16 verification pass is on hold —
  only worth doing if a controller stays on old firmware longer than
  expected.
- Rendered API docs never previewed (MkDocs/mkdocstrings). Worth one
  `mkdocs build --strict` (needs `warn_unknown_params: false`; see
  `docs/docstring-style.md`).
- Cross-device custom-palette *fuzzy-match* unification (item 8) — still
  unbuilt (the deterministic propagation half is done, see item 8's
  bullet); design captured in `docs/project_archive_ref/palette-
  unification-design-2026-09-13.md`; the segment diff's `palette_identity`
  hook is where it plugs in once built. Needs a `wled_fleet_probe.py`
  noise-floor measurement before a distance threshold can even be chosen.
- Real-hardware verification of `push_palette()`/`propagate_palette()`/
  `PaletteBuilder` (item 8, built 2026-10-12 but only against the mocked
  test suite so far) — confirm the multipart upload actually lands on a
  real controller, the id math matches its real `/json/palx`, and the
  terminal-stop fix actually prevents the white-fade bug, via
  `wled_fleet_probe.py` against `t0`/`t1`.
- `handlePresets()` timing race (item 11) — unconfirmed empirically; no
  dedicated test coverage yet; playlist *ongoing* drift not addressed.
- Sporadic `WLEDInvalidResponseError` — same root cause as the ESP8266
  fix; worth one more fleet-probe confirmation (now easy — the machine
  running Claude Code can reach the LAN directly).
- `Installation.curr_layout` is installation-wide (set even by a
  single-controller `set_layout(name, ctrl_name)`) and is now only used by
  `sync_save(prepend_layout=...)`; the per-controller truth is
  `Device.active_layout`/`applied_layout`. Worth deciding whether
  `sync_save()` should switch over.
- `set_layout()` still leaves `on`/segment-`bri` from a previous look on
  a reused id — deliberately not part of the structural fix; it's item
  14 section C's "do defaults fire on a layout switch" question.
- `State` model: `error` can appear in state responses and isn't modeled
  (would trip the unknown-field warning).
- Confirm/fix the 5 custom palette ids from the 0.16 upgrade — original
  task still open; `PaletteIndexStore`-backed tooling now more capable.
- Decide whether `Installation` should ever span tree + house once
  `h0`/`h1` are reactivated.
- Automated cross-device content replay for preset backfill — explicitly
  scoped out of `sync_save()` as real-but-separate; this is item 14's
  section D/E, not forgotten, just tracked at the bigger scope now.
- Decide the effect-class identifier-sanitizing convention (item 6) and
  the parameter-sweep interaction model (item 7).
- Consider exposing more of `Bus`'s fields for other uses.
- Research WLED's UDP sync-groups mechanism (item 10 prereq).
- Before publishing: see Open-sourcing prep above (LICENSE, CI, README,
  MkDocs site, grep-sweep re-run).
- Open questions the `where_tags` DSL (item 13) left deliberately
  unresolved: quoting (no mechanism in v1; tag names are all plain
  identifiers today, cheapest future fix is restricting tag-name
  creation rather than adding grammar), and unknown-tag handling
  (currently silent-no-match, matching `seg_tags`'s existing convention;
  a `strict=True` validation mode was considered, not built).
