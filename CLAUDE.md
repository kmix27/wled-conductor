# CLAUDE.md — wled_conductor

## What this is

`wled_conductor` unifies multiple WLED controllers (ESP32/ESP8266) into one
`Installation` addressable by name, tag, and boolean tag query. WLED's own
UI/API is scoped to a single controller, but every real installation here
spans more than one (a sycamore tree on two Dig-Octa Brainboard-32-8L
controllers `t0`/`t1`; a house wired for two more, `h0`/`h1`, currently
inactive). User docs: `docs/` (an MkDocs site: Getting started,
Concepts, Guides, API). Internals: `docs/architecture.md`. Open work:
`docs/roadmap.md`. Docstring and docs-site conventions:
`docs/docstring-style.md`.

## Environment — read before running anything

- Repo: `~/projects/wled/wled_conductor` (git, `main` branch, local commits
  only, no remote configured). Commit author uses a GitHub noreply email
  set via **local** (not global) `git config` — don't change it.
- venv: `~/projects/wled/.venv` — **outside** this repo folder. VS Code's
  `python.defaultInterpreterPath` is already pinned to it in
  `.vscode/settings.json`. Requires Python 3.11+ (`pyproject.toml` pins
  `wled>=0.17.0`, which needs 3.11+).
- **Known gotcha:** Anaconda is also installed on this machine. A bare
  `pytest` on `PATH` can resolve to Anaconda's copy (no `pytest-asyncio`)
  even when `(.venv)` shows active in the prompt. Before trusting a test
  run, confirm with `which python` / `which pytest` — both should resolve
  inside `~/projects/wled/.venv`. If not: `pip install -e ".[dev]"` in
  that venv.
- **Run the real suite: `pytest`.** Baseline: 1123 passed, 0 failed,
  0 skipped (the widget tests skip without `ipywidgets`/`matplotlib`
  installed), in a few seconds -- `conftest.py` forces matplotlib's
  headless Agg backend.
- **Docs site:** `pip install -e ".[docs]"`, then `mkdocs serve` (preview)
  or `mkdocs build` (strict — any warning, broken link or anchor fails
  it). Code shown on the site lives in `docs/examples/*.py` and is run by
  `tests/test_docs_examples.py`, printed output included; a behavior
  change that breaks an example fails the suite. Site rules:
  `docs/docstring-style.md`.
- Hardware is directly reachable from this machine (`192.168.1.x`).
  `wled_fleet_probe.py` (gitignored — read/modify it freely as a
  live-hardware feedback loop, see `.gitignore` for the standing
  exception) can be run straight against the real fleet when a change
  needs real-hardware confirmation, not just the mocked test suite.
  `wled_tree_probe.py` (also gitignored, same exception) is the venue
  for live cause-and-effect experiments that write state: it only
  touches the `tree` installation, restores what it changes, and
  writes `wled_tree_report_<experiment>_<ts>.json`.

## Working conventions

- **Docs change with the code.** A user-visible change updates the
  affected Concepts/Guides page and its example in the same commit, and
  new public API gets a home on its API page (`tests/test_docs_site.py`
  checks).
- **`docs/*.md` hold current state only.** Edit the relevant bullet in
  place when something changes. Do **not** append a dated
  "Update, <date>:" paragraph. If a design changes, rewrite the sentence;
  don't append to it.
- **Pre-release: only what *is* gets documented.** The package has never
  been released, so nothing earlier happened as far as a reader is
  concerned. Docs, docstrings, comments and tests describe current
  behavior — no "used to", "was removed", "regression for the bug
  where…", dates, or roadmap labels — and no compatibility code for
  earlier development states.
- **History lives in git.** Write descriptive commit messages — what
  changed and why, not just what. Project history from before this repo
  became the record (bug hunts, rejected designs, real-hardware findings)
  is archived in the "LED installations" Claude project on claude.ai —
  if you need a specific past finding, ask the user to pull it rather
  than guessing or re-deriving it.
- **Docstrings follow `docs/docstring-style.md` exactly.** A new or
  changed function/field/module ships docstrings in that style in the
  same commit, not as a separate pass.
- **Verification bar for "I fixed a bug":** run the suite against the
  edited tree, and when the claim is "this was actually broken," also
  reproduce the failure against the pre-fix code (revert-and-confirm-fail)
  rather than treating a clean post-fix run alone as proof.
- **`effect_defs.py` is generated** by `scripts/gen_effect_defs.py`
  (from WLED's `FX.cpp` per release plus the WLED docs' effect
  descriptions, both cached under `scripts/`). Never hand-edit it:
  change the generator and rerun it; `--refresh` re-fetches after a new
  WLED release, and an unclassified control relabel stops it until it's
  added to `RENAMED` or `REDEFINED`. Wording fixes to WLED's effect
  descriptions go in `DESCRIPTION_EDITS`, not the cached JSON.
  `palette_defs.py` is generated the same way by
  `scripts/gen_palette_defs.py` (WLED's `JSON_palette_names` per
  release, cached in `scripts/wled_palette_names.json`); it stops if a
  release renames, removes or moves a built-in palette.
- **Config is user data, not package code, and never goes in this repo:**
  installation configs live in `~/.wled_conductor/installations/<name>.json`;
  device-facts state lives in `~/.wled_conductor/device_state.json`.
- **Open-sourcing is an eventual intent, not yet done.** Don't assume the
  tree is clean of user-specific references (real IPs, install names);
  see `docs/roadmap.md`'s open-sourcing section.

## Package layout

```
wled_conductor/
├── pyproject.toml
├── README.md
├── src/wled_conductor/
│   ├── __init__.py       # public API surface
│   ├── colors.py         # Color (incl. hex), CVal, RGB, CTemp, LEDUtils, ColorUtils
│   ├── named_colors.py    # Colors enum: pure primaries + the xkcd color survey
│   ├── xkcd_colors.py      # XKCD_COLORS: vendored {name: hex} survey data
│   ├── const.py          # MIN/MAX_PRESET_ID; ColorConstants, PaletteConstants, APIRoutes
│   ├── models.py          # Segment, State, Bus; version-aware palette id classification
│   ├── effects.py         # Effect/EffectCatalog: effect values, resolved per controller
│   ├── effect_defs.py     # GENERATED by scripts/gen_effect_defs.py: one class per WLED effect
│   ├── palettes.py        # Palette/PaletteCatalog/PaletteGradient: palette values, resolved per controller
│   ├── palette_defs.py    # GENERATED by scripts/gen_palette_defs.py: one value per WLED built-in palette
│   ├── segment_diff.py    # structured segment/state diff (drift verdicts)
│   ├── device_state.py     # DeviceStateStore/AppliedLayout (~/.wled_conductor/device_state.json)
│   ├── push_log.py         # PushLog/PushRecord: every installation push (~/.wled_conductor/push_log/)
│   ├── _jsonfile.py        # atomic JSON writes + schema check
│   ├── config.py          # InstallationConfig/ControllerConfig/LayoutEntry
│   ├── layout_plan.py      # LayoutPlan — targeted layout authoring from boundaries
│   ├── device.py           # Device — one physical WLED controller
│   ├── installation.py      # Installation — merges Devices into one namespace
│   ├── boundary_finder.py    # BoundaryIndexStore/DeviceIdentity/BusIdentity
│   ├── runs.py               # Run — named boundary-to-boundary LED range on one bus
│   ├── live_stream.py        # LiveFeed/ViewStream — the live view, streamed
│   ├── recording.py          # Recording — a stream's frames on disk, with the look that made them
│   ├── live_view.py          # View/Stroke/Drawing/ViewBinding/LiveFrame/ViewCapture — live spatial view
│   ├── boundary_slider.py     # BoundarySlider (ipywidgets, optional dep)
│   ├── view_binder.py         # ViewBinder: bind a drawing to runs (ipywidgets, optional dep)
│   ├── palette_index.py        # PaletteIndexStore
│   ├── palette_sync.py          # SyncedPaletteStore + gradient-stop helpers
│   ├── palette_builder.py       # PaletteBuilder (ipywidgets, optional dep)
│   ├── preset_sync.py           # SyncedPresetStore
│   ├── tag_query.py              # where_tags boolean tag-query DSL
│   ├── _async.py                  # gather_await decorator + fetch helpers
│   └── parse_effect_metadata.py    # /json/fxdata parser
├── scripts/gen_effect_defs.py   # regenerates effect_defs.py from WLED's FX.cpp per release
├── scripts/gen_palette_defs.py  # regenerates palette_defs.py from WLED's palette names per release
└── tests/   # pytest, mocked WLED client, no network required
```

See `docs/architecture.md` for what each module actually does and why,
and `docs/roadmap.md` for open items and next steps.

```
docs/
├── index.md, getting-started.md, glossary.md
├── concepts/    # the why: layouts, selectors, sync, drift, palettes, data, firmware
├── guides/      # task recipes, built from tested examples
├── api/         # mkdocstrings pages (installation.md/device.md are sectioned)
├── examples/    # the code every page shows; run by tests/test_docs_examples.py
├── architecture.md, docstring-style.md   # contributor pages
└── roadmap.md   # open work; not part of the site
```
