# CLAUDE.md — wled_conductor

## What this is

`wled_conductor` unifies multiple WLED controllers (ESP32/ESP8266) into one
`Installation` addressable by name, tag, and boolean tag query. WLED's own
UI/API is scoped to a single controller, but every real installation here
spans more than one (a sycamore tree on two Dig-Octa Brainboard-32-8L
controllers `t0`/`t1`; a house wired for two more, `h0`/`h1`, currently
inactive). Full design: `docs/architecture.md`. Status/backlog:
`docs/roadmap.md`. Docstring conventions: `docs/docstring-style.md`.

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
- **Just run the real suite: `pytest`.** No sandbox mirror venv, no
  AST-equivalence workaround, no offline stub harness — those existed
  only because an earlier cloud-sandbox workflow couldn't reach this
  venv, the LAN, or PyPI. None of that applies running locally. Baseline:
  584 passed, 0 failed, 0 skipped (the widget tests skip without
  `ipywidgets`/`matplotlib` installed).
- Hardware is directly reachable from this machine (`192.168.1.x`).
  `wled_fleet_probe.py` (gitignored — read/modify it freely as a
  live-hardware feedback loop, see `.gitignore` for the standing
  exception) can be run straight against the real fleet when a change
  needs real-hardware confirmation, not just the mocked test suite.

## Working conventions

- **`docs/*.md` hold current state only.** Edit the relevant bullet in
  place when something changes. Do **not** append a dated
  "Update, 2026-...:" paragraph — that habit is exactly what made these
  docs unmanageable before this handoff (one doc hit 60KB of duplicated
  narrative). If a design changes, rewrite the sentence; don't append to it.
- **History now lives in git, not in a separate journal.** Write
  descriptive commit messages — what changed and why, not just what.
  That's the replacement for the old per-session "journal fragment"
  habit. Pre-2026-09-11 project history (bug hunts, rejected designs,
  real-hardware findings) is archived in the "LED installations" Claude
  project on claude.ai, not in this repo — if you need a specific past
  finding, ask the user to pull it rather than guessing or re-deriving it.
- **Docstrings follow `docs/docstring-style.md` exactly.** A new or
  changed function/field/module ships docstrings in that style in the
  same commit, not as a separate pass.
- **Verification bar for "I fixed a bug":** run the suite against the
  edited tree, and when the claim is "this was actually broken," also
  reproduce the failure against the pre-fix code (revert-and-confirm-fail)
  rather than treating a clean post-fix run alone as proof.
- **Config is user data, not package code, and never goes in this repo:**
  installation configs live in `~/.wled_conductor/installations/<name>.json`;
  device-facts state lives in `~/.wled_conductor/device_state.json`.
- **Open-sourcing is an eventual intent, not yet done.** Real IPs/install
  names were scrubbed once (2026-08-13) but code added since hasn't been
  re-swept; don't assume the tree is clean of user-specific references
  outside what's already documented in `docs/roadmap.md`'s open-sourcing
  section.

## Package layout

```
wled_conductor/
├── pyproject.toml
├── README.md
├── src/wled_conductor/
│   ├── __init__.py       # public API surface
│   ├── colors.py         # Color (incl. hex), CVal, RGB, CTemp, LEDUtils, ColorUtils
│   ├── named_colors.py    # Colors enum: RED/BLACK/GREEN/WHITE + the xkcd color survey
│   ├── xkcd_colors.py      # XKCD_COLORS: vendored {name: hex} survey data
│   ├── const.py          # MIN/MAX_PRESET_ID; ColorConstants, PaletteConstants, APIRoutes
│   ├── models.py          # Segment, State, Bus; version-aware palette id classification
│   ├── segment_diff.py    # structured segment/state diff (roadmap item 14)
│   ├── device_state.py     # DeviceStateStore/AppliedLayout (~/.wled_conductor/device_state.json)
│   ├── _jsonfile.py        # atomic JSON writes + schema check
│   ├── config.py          # InstallationConfig/ControllerConfig/LayoutEntry
│   ├── layout_plan.py      # LayoutPlan — targeted layout authoring (roadmap item 14 section A)
│   ├── device.py           # Device — one physical WLED controller
│   ├── installation.py      # Installation — merges Devices into one namespace
│   ├── boundary_finder.py    # BoundaryIndexStore/DeviceIdentity/BusIdentity
│   ├── boundary_slider.py     # BoundarySlider (ipywidgets, optional dep)
│   ├── palette_index.py        # PaletteIndexStore
│   ├── preset_sync.py           # SyncedPresetStore
│   ├── tag_query.py              # where_tags boolean tag-query DSL
│   ├── _async.py                  # gather_await decorator + fetch helpers
│   └── parse_effect_metadata.py    # /json/fxdata parser
└── tests/   # pytest, mocked WLED client, no network required
```

See `docs/architecture.md` for what each module actually does and why.

## Status snapshot (as of the 2026-09-11 handoff)

Done: items 1, 2, 3, 4 (v1), 5, 9, 11, 13. Item 8: palette dimension done,
presets dimension has a first implementation, cross-device custom-palette
identity still open. Item 14 (config data model refactor): Phase 0,
section B (device-facts + config-file persistence), and section A's
targeted-authoring builder (`layout_plan.py`) done and applied. Not
started: 6, 7, 10. Full detail, open items, and exact next steps:
`docs/roadmap.md`.
