# wled_conductor

A small control layer on top of the [WLED](https://kno.wled.ge/) JSON API for
installations driven by *more than one* controller. WLED's own UI (and the
underlying `/json` API) only ever knows about a single device. This package's
`Installation` class merges named segments from several `Device` objects into
one flat, addressable namespace, so a fixture can be targeted by its physical
name or location without the caller having to know or care which controller
it's actually wired to.

This grew out of ad-hoc experimentation in a Jupyter notebook and has been
extracted into a proper, tested package. The class shapes, method names, and
calling conventions are deliberately unchanged from that prototype, so
existing muscle memory (and any WLED presets saved while using it) still
applies. What changed is: it's now an installable package with a test suite
instead of notebook cells, and a handful of bugs found while porting are
fixed (see below).

## Install

```bash
pip install -e .          # from this directory
pip install -e ".[dev]"   # + pytest, for running the test suite
```

Requires Python 3.10+. Depends on the `wled` PyPI package (async WLED HTTP
client) and `numpy`. `matplotlib` is only needed for the debug plotting
helper (`LEDUtils.show_tints`) and is an optional extra (`pip install -e
".[plot]"`).

## Quickstart

```python
from wled_conductor import Installation, Segment

# Two controllers driving segments of one physical installation.
# named_segments is a {layout_name: [entries]} dict: one or more named
# layouts per controller, switched with set_layout().
MY_INSTALL = {
    "c0": {
        "ip": "192.0.2.10",
        "named_segments": {
            "strings": [
                ("string_00", Segment(id=0, start=0, stop=130)),
                ("string_01", Segment(id=1, start=130, stop=260)),
                # ...
            ],
        },
    },
    "c1": {
        "ip": "192.0.2.11",
        "named_segments": {"strings": [...]},
    },
}

install = await Installation.create(MY_INSTALL)
await install.set_layout("strings").sync()  # create() never pushes geometry

# Targets string_00 on c0 and string_10 on c1 in one call, even though
# they're two different physical controllers.
await install.seg(seg_kwd="string", bri=120).sync()

# Substring matching works the same way for effects/palette/speed:
await install.eff(5, seg_kwd="string_0").pal(3).sync()

# Save the current look as the same preset on every controller.
await install.sync_save("warm_glow")
```

## Module layout

| File | What's in it |
|---|---|
| `colors.py` | `Color`, `Colors`, `CVal`, `RGB`, `CTemp`, and `LEDUtils` (the `tinted_white` candle-flicker generator and `even_segs`, a segment-boundary calculator for strings whose data signal is split partway along their physical run). |
| `models.py` | `Segment` and `State` — typed mirrors of WLED's JSON shapes that track *which* fields you've changed locally, so only a diff gets sent on `.update()` instead of the whole state. |
| `device.py` | `Device` — one physical WLED controller: connects, reads state, and exposes segment-targeted setters (by id, name, "even"/"odd", or `grp_<n>`). |
| `installation.py` | `Installation` — a named collection of `Device`s whose named segments are merged into one cross-controller namespace (`seg_idx`); chained commands (`seg()`/`eff()`/`pal()`/`set_layout()`/...) are pushed to every controller concurrently by `sync()`. Also `load()`/`save_cfg()` (config files), tagging (`tag()`/`add_tag_where()`/`where_tags`), `layout_drift()`, and preset sync (`sync_save()`). |
| `config.py` | `InstallationConfig` — the config as an owned model (`Installation.cfg`) and as a file under `~/.wled_conductor/installations/`: atomic writes, versioned history, refuses to overwrite a hand edit. |
| `device_state.py` | `DeviceStateStore` — which layout was last pushed to each controller, and exactly what was sent (`~/.wled_conductor/device_state.json`). |
| `segment_diff.py` | Field-by-field segment/state comparison with a verdict per field (what a difference *means*), used by `layout_drift()` and `Device.changes_since()`. |
| `_async.py` | `gather_await`, the decorator `Installation` uses to run per-controller update coroutines concurrently. |

## Your installation's config

`Installation.create(...)` takes `{"controller_name": {"ip": ...,
"named_segments": {layout_name: [entries]}}}`. The older flat-list
`named_segments` form (applied at create time) was removed; a list now
raises `TypeError`; wrap it as `{"<layout_name>": [...]}`.

Config data (IPs, named segments, which controllers exist) is user- and
installation-specific, so it lives outside the package, in
`~/.wled_conductor/installations/<name>.json` — one hand-editable JSON file
per installation:

```python
from wled_conductor import Installation, InstallationConfig

InstallationConfig.from_dict(MY_INSTALL).save("home")  # one-time import; contacts nothing
install = await Installation.load("home")               # create() from the file
install.tag("string_00", "porch", persist=True)         # written back to the file
install.save_cfg()                                      # or save the whole config
```

Writes are atomic, keep the previous 20 versions in
`installations/.history/<name>/`, and refuse to overwrite the file if it was
edited by hand since it was loaded. `"enabled": false` on a controller keeps
it in the file without connecting to it. `create(dict)` keeps working, and
`save_cfg("name")` turns a dict-built installation into a file.

## Bugs fixed while porting

All are covered by regression tests in `tests/`.

- **`Device.unreverse()`** set `rev=True` — identical to `reverse()`. Now
  correctly sets `rev=False`.
- **`Installation.sync_eff` / `sync_pal` / `sync_speed`** called
  `Device.set_effect` / `set_pal` / `set_speed`, which never existed —
  calling any of the three raised `AttributeError` immediately. Those methods
  now exist on `Device`, and all three `sync_*` methods accept an optional
  `seg_kwd`/`seg_id` for consistency with `sync_seg`.
- **`Device.illuminate_index`**: the `seg_id=None` ("all segments") branch
  encoded color as a hex string while the single-segment branch used an RGB
  list, for no functional reason. Both now use the same encoding.
- **`Device._set_indexed_color`** raised if a segment's `col` hadn't been
  populated yet (`None`); it now defaults to three black slots first, and
  resolves `seg_id` through the same name/group-aware lookup every other
  setter uses (the original only accepted a literal list index here).
- **`State.todict()`** filtered on `v not in ['seg']` — comparing each
  *value* to the string `"seg"`, which is never true — instead of filtering
  the `"seg"` *key* out of the generic dict before re-adding the properly
  resolved segment list. Harmless in practice (the `seg` key was
  unconditionally overwritten right after), but did a full recursive
  `asdict()` of every segment for nothing. Fixed to filter by key.
- **`State.seg_id_update()`** used `self.seg[s]` (list position) to look up a
  segment by id, when everything else about it (including its own
  "does this id exist" check) is keyed off `self._seg_map` (segment `id`
  field). Harmless today because ids happen to match list position, but
  fragile — fixed to use the id-keyed map consistently.
- **`Installation.sync()`** built a `commands` dict from every controller's
  pending diff and then never used it before firing the real update
  coroutines. Removed the dead computation.
- **`LEDUtils.show_tints`** referenced a bare `tinted_white` name (undefined
  — it's a staticmethod, `LEDUtils.tinted_white`) and tried to splat-unpack
  an already-built `Color` object. Both fixed; `matplotlib` import made lazy
  so it's not a hard dependency of the whole package.
- **`State`/`Segment` construction crashed on any field the connected
  firmware sends that this package hadn't modeled** — e.g. upgrading to WLED
  0.16.1 (which added a new top-level `bs` "blending style" field to
  `/json/state`) raised `TypeError: State.__init__() got an unexpected
  keyword argument 'bs'` immediately on connect, since the prototype built
  these with a bare `State(**data)` / `Segment(**data)` and dataclasses
  reject unrecognized kwargs. `bs` (and several other documented-but-missing
  fields — see below) are now modeled, and construction goes through
  `State.from_json()` / `Segment.from_json()`, which drop *any* still-unknown
  field with a `warnings.warn()` instead of raising — so the next firmware
  update that adds something new degrades to a warning, not a broken
  connection. Unknown fields are kept on `._unknown` for inspection.

## Custom palettes: `device.palettes` doesn't include them, and never has

`Device.palettes` is populated straight from the plain `GET /json` response's
`"palettes"` array. That array is a **hardcoded, compile-time list of
built-in palette names** baked into the WLED firmware binary — it has never
been generated from the device's actual palette list, at any version, so it
has never included custom or usermod (e.g. AudioReactive-generated)
palettes. If `device.palettes` looks short (built-in count only, e.g. ~72)
compared to what you see in the WLED UI, that's expected — it's not this
package dropping anything.

To see custom/usermod palette data, use:

```python
data = await d.fetch_custom_palette_data()   # {palette_id: raw_gradient_stops}
```

This pages through WLED's separate `/json/palx?page=N` endpoint. Note it
returns *raw gradient color-stop data*, not names — custom palettes have no
name in the API at all (the upload format is just `{"palette": [...]}`).

This specifically matters since **WLED 0.16 renumbered custom palettes** to
count down from id 200 (200, 199, 198, ... in upload order), reserving ids
201-255 for usermod palettes. Presets saved before that renumbering
reference the *old* ids (which used to be assigned right after the built-in
list, so they varied by firmware build) and now silently resolve to whatever
built-in palette happens to occupy that old number — which also shifted,
since 0.16 added roughly 800 new built-in palettes from the cpt-city
collection. There's no in-place migration; WLED's own docs say plainly you
need to re-save affected presets. `fetch_custom_palette_data()` lets you
diff the returned gradient stops against your original `palette*.json` files
to confirm which new id (200, 199, 198, ...) is which before you do.

## Field coverage vs. the WLED JSON API docs

Cross-checked against https://kno.wled.ge/interfaces/json-api/ (2026-08-13).
`Segment` and `State` now cover every documented field, including ones that
weren't modeled before this pass: top-level `sb`, `ib`, `sc`, `pdel`, `v`,
`rb`, `live`, `time`, `playlist`, `rmcpal`, `np`, and `bs`; per-segment
`startY`, `stopY`, `fxdef`, `lx`, `ly`. `State.AudioReactive` is kept as-is
even though it isn't part of the core JSON API — it's the AudioReactive
usermod's top-level state key, present if that usermod is compiled in.

This is a snapshot, not a guarantee: WLED's JSON API grows over time, and any
field added after this was written will hit the `.from_json()` fallback
above (a warning, not a crash) until someone adds it to `models.py`. If you
hit that warning, the fix is almost always just adding the new field name to
the relevant dataclass in `models.py` with the right type.

## Docs site

```bash
pip install -e ".[docs]"
mkdocs serve   # http://127.0.0.1:8000
```

API reference is rendered from the docstrings (`mkdocs.yml`; conventions in
`docs/docstring-style.md`).

## Running the tests

```bash
pytest
```

Tests run against a `FakeWLEDClient` (see `tests/conftest.py`) that mimics
the shape of a real device's `/json` responses in memory — no network access
or real controller required. This also means CI/local test runs are safe to
run even when your actual controllers are powered off or unreachable.
