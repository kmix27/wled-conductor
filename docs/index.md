---
hide:
  - navigation
---

# wled-conductor

**Turn every WLED controller in an installation into one instrument.**

[WLED](https://kno.wled.ge/) is remarkably capable: rich effects,
palettes and presets on inexpensive hardware. But it thinks in one
controller at a time, and
real installations rarely stay that small. A roofline is split across two
boards to stay under pixel and current limits, a sculpture's strings
fan out over several controllers, and even a single controller driving
eight strings turns every creative idea into bookkeeping. You count LEDs
to find where a post ends and a beam begins, you remember that segment 5
is the beam on one board but segment 3 on the other, and you save the same
preset and upload the same palette device by device, hoping the ids line
up.

UDP sync can mirror a look from one board to the others, but it doesn't
give you one place to address the parts of the whole. wled-conductor
takes care of that bookkeeping. You describe your
hardware once: which controllers you have, and where each physical part
starts and ends. From then on you address the *installation* by what
things are called, not by which board they're wired to.

```python
--8<-- "docs/examples/guides.py:home"
```

## What *wled_conductor* takes off your plate

| Doing it by hand in WLED | With wled-conductor |
|---|---|
| Count pixels to find each region, per controller, and type start/stop into each segment | Find a boundary once with a [sweep, bisection or slider](getting-started.md#3-find-the-boundaries); [layouts are generated](concepts/layouts.md) from it |
| Remember which segment id is which part on which controller | Address [named segments](concepts/selectors.md) by name, tag, or a tag query like `"(post \| beam) & !street"` |
| Re-create segments by hand to switch between "whole strings" and "posts and beams" | [`set_layout("boundary")`](guides/layouts.md): one call, every controller |
| Repeat each change on each controller, out of step with each other | Chain changes; [`sync()`](concepts/sync.md) pushes them to every controller at once |
| Save a preset on each device and hope the ids match | [`sync_save()`](guides/presets-palettes.md#save-a-look-everywhere) writes one id everywhere and tracks coverage |
| Upload a custom palette to each device; ids shift between firmware versions | [`push_palette()`](guides/presets-palettes.md#share-a-custom-palette) puts identical data in one slot everywhere, under a name: `pal(inst.palettes.DuskSky)` |
| Discover days later that someone changed a segment in the WLED app | [`layout_drift()`](concepts/drift.md) reports exactly what changed, and where |

## Key concepts

<div class="grid cards" markdown>

-   :material-sitemap: **[Installation](concepts/index.md)**

    ---

    Every controller you own, merged into one namespace. Each controller
    stays reachable on its own (`inst.p0`) when you need it.

-   :material-ruler: **[Boundaries and layouts](concepts/layouts.md)**

    ---

    Mark where physical parts begin and end once. Layouts are named
    segment plans built from those marks, switched with one call.

-   :material-tag-multiple: **[Selectors and tags](concepts/selectors.md)**

    ---

    Pick segments by name substring, by tag, or with a boolean tag
    query. Tags come for free from segment names.

-   :material-send: **[Queue, then sync](concepts/sync.md)**

    ---

    Calls queue changes locally and chain. `sync()` sends each controller
    only what changed, all at once. `revert()` steps back.

-   :material-compare: **[Drift](concepts/drift.md)**

    ---

    Compare what's live on the hardware against what you applied, field
    by field, with a verdict on what each difference means.

-   :material-palette: **[Presets and palettes](concepts/palettes-presets.md)**

    ---

    Save and share looks across the installation: one preset id, and
    custom palettes by name, everywhere.

</div>

## Who it's for

You tune effects until they're just right, and you want them running
exactly where you put them, on hardware you spent far too long building.
You've fought the UI, dabbled with the API, and want more out of WLED
than either has easily given you.

- **Multi-controller builds.** Sculptures, trees, pergolas, building
  facades and rooflines that are wired to more than one board and should
  behave as one piece.
- **Dense single controllers.** One board driving many strings that you
  want to slice several ways: whole strings for one look, posts and beams
  for another, overlays for a third. Everything here works with
  [one controller](guides/single-device.md) too.
- **People who'd rather script than click.** Looks become a few lines of
  Python that you can rerun, version and tweak, from a script or a
  Jupyter notebook.

## What it isn't

- **Not a WLED replacement.** WLED still runs the effects. This package
  drives WLED's own JSON API, so everything you set up here is also
  visible in the WLED app.
- **Not a hardware setup tool.** Flash WLED and configure each LED
  output (pins, counts, color order) in WLED first. See
  [Firmware and hardware](concepts/firmware.md).
- **Not a real-time pixel streamer.** It doesn't push frames over
  DDP/E1.31. It sets segments, effects, palettes and presets, and lets
  each controller render.
- **Not a sequencer.** There's no timeline and no choreographing frames
  to music, as in xLights. You build looks that run on the hardware,
  through precise, dynamic control over its configuration, and recall
  them by name.

## Install

wled-conductor needs Python 3.11+ and controllers running WLED on your
network.

```bash
pip install -e .                 # from a clone of the repository
pip install -e ".[widgets]"      # + the notebook slider and palette builder
```

## Where to next

- **[Getting started](getting-started.md):** from controllers on the
  network to a whole-installation look, step by step.
- **[Concepts](concepts/index.md):** how the pieces fit together, and why.
- **[Guides](guides/index.md):** task-by-task recipes.
- **[API reference](api/index.md):** every class and method.
