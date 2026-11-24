# Getting started

This walk-through takes an installation from "controllers on the
network" to "every part of it named, tagged, and playing one look". It
uses a running example: a **pergola** wired to two controllers, `p0` and
`p1`. Each controller drives four LED strings of 100 pixels, and every
string climbs a post for 40 pixels, then runs along a beam for 60.

```mermaid
flowchart LR
    subgraph p0 [controller p0]
        direction TB
        a0["string 0: post 0-39 | beam 40-99"]
        a1["string 1"]
        a2["string 2"]
        a3["string 3"]
    end
    subgraph p1 [controller p1]
        direction TB
        b0["string 0: post 0-39 | beam 40-99"]
        b1["string 1"]
        b2["string 2"]
        b3["string 3"]
    end
```

By the end, `inst.seg(where_tags="beam", ...)` reaches all eight beams
across both boards, and one call switches the whole pergola between
"whole strings" and "posts and beams".

!!! tip "Run it in a notebook"
    The examples use top-level `await`, which works as-is in Jupyter and
    IPython. In a plain script, put the code in an `async def main()` and
    call `asyncio.run(main())`.

## 1. Before you start

wled-conductor drives controllers that already run WLED. Do this part in
WLED's own web UI on each controller:

- Flash WLED and join it to your network. Give each controller a fixed
  IP address (a DHCP reservation is easiest).
- Under **Config → LED Preferences**, add one LED output per physical
  string, with its GPIO pin, LED count and color order. These outputs are
  what wled-conductor calls [buses](glossary.md#bus).

Nothing else needs configuring in WLED: no segments, presets or sync
groups. wled-conductor creates those.

Install the package (Python 3.11+):

```bash
pip install -e ".[widgets]"   # from a clone; [widgets] adds the notebook tools
```

## 2. Connect

An installation is described by a small config: a name for each
controller and its IP address. Save it once, then load it by name.

```python
--8<-- "docs/examples/tutorial.py:connect"
```

`save()` writes `~/.wled_conductor/installations/pergola.json`, a plain
JSON file you can [edit by hand](concepts/data.md#the-installation-config).
[`Installation.load()`][wled_conductor.installation.Installation.load]
connects to every controller in it. A controller that doesn't answer is
retried, then left out with a warning and listed in `inst.failed`; the
rest still work. Each controller is also an attribute: `inst.p0` is that
controller's [`Device`][wled_conductor.device.Device].

`load()` changes nothing on the hardware. Whatever is running keeps
running until you push something.

[`show_log()`][wled_conductor.log.show_log] is optional: it prints what
each call does, such as every command a push sends and a line for each
preset saved. Without it the package stays quiet, which is what you
want in a script. `show_log("INFO")` keeps the summaries and drops the
commands. See [What a push reports](concepts/sync.md#what-a-push-reports).

Each controller's physical outputs come from WLED's own LED config:

```python
--8<-- "docs/examples/tutorial.py:buses"
```

## 3. Find the boundaries

A **boundary** is a pixel where one physical part ends and the next
begins: here, the top of each post. You find it by lighting pixels on the
real hardware and watching where they land. Three tools help, from
coarse to fine. They all leave the controller exactly as they found it,
and none of their commands land in the [undo history](concepts/sync.md#history).

**Sweep** lights every *n*th pixel in turn, so you can see roughly where
the landmark falls:

```python
--8<-- "docs/examples/tutorial.py:sweep"
```

**Bisect** homes in on the exact pixel by asking you yes/no questions,
in about seven steps for a 100-pixel string:

```python
--8<-- "docs/examples/tutorial.py:bisect"
```

**Slider** (in Jupyter) lights one pixel at a time as you drag, with a
button that records the boundary:

```python
--8<-- "docs/examples/tutorial.py:slider"
```

Once you know the indices, record them. Boundaries are stored per
physical string, so the same label on different strings never collides.
Name them `<part>_start` / `<part>_end`. That convention is what lets
step 4 turn them into named segments.

```python
--8<-- "docs/examples/tutorial.py:mark"
```

`mark_uniform_boundary()` is the shortcut for controllers whose strings
all share one pattern. When strings differ, mark each one with
[`mark_boundary()`][wled_conductor.installation.Installation.mark_boundary].
Every mark is saved to `~/.wled_conductor/boundary_indices.json`
immediately, keyed by the controller's hardware identity, so you only
ever do this once.

!!! note "Why boundaries, not segments?"
    Boundaries describe the *hardware*; segments are one way to slice it.
    Recording boundaries once lets you build many different
    [layouts](concepts/layouts.md) from them later without going back to
    the ladder.

## 4. Generate layouts

A **layout** is a named plan of segments for a controller. From the
boundaries, wled-conductor can generate five standard layouts per
controller, from "one segment per string" to "every part, plus an
overlay on top of each":

```python
--8<-- "docs/examples/tutorial.py:generate"
```

Segment names follow `<controller>_s<string>_<part>`, so `p0_s1_beam` is
the beam of string 1 on `p0`. `overlay_bm` is the
[blend mode](glossary.md#blend-mode) used by the overlay layouts.
`save_cfg()` writes the layouts into the config file. Nothing has been
sent to the controllers yet.

| Layout | What it makes, per string |
|---|---|
| `string` | One segment for the whole string |
| `boundary` | One segment per part (post, beam) |
| `string_overlay` | Whole string, plus an overlay segment on top of it |
| `boundary_string_overlay` | Each part, plus one whole-string overlay |
| `boundary_overlay` | Each part, plus an overlay on top of each part |

When you need something other than these patterns, such as one segment
spanning two strings or a region that ignores a boundary, write it
yourself with a [layout plan](guides/layouts.md#author-a-custom-layout).

## 5. Apply and verify

```python
--8<-- "docs/examples/tutorial.py:apply"
```

[`set_layout()`][wled_conductor.installation.Installation.set_layout]
stages the layout's segments on every controller that has it.
[`sync()`][wled_conductor.installation.Installation.sync] pushes them, one
request per controller, all at once.
[`layout_drift()`][wled_conductor.installation.Installation.layout_drift]
reads the live segments back and confirms they match. Later, it's how
you find out that something changed behind your back. See
[Drift](concepts/drift.md).

## 6. Tag

Every generated segment is already tagged with the pieces of its name,
plus `even`/`odd` from its string number and `primary` (or `overlay` in
overlay layouts). Add your own tags for groupings that names can't
express:

```python
--8<-- "docs/examples/tutorial.py:tags"
```

`where_tags` takes a boolean expression over tags: `&` (and), `|` (or),
`!` (not) and parentheses. `persist=True` writes the tags into the
config file, so they're there next session. See
[Selecting segments](concepts/selectors.md).

## 7. Make a look

Now the payoff. Each call below picks segments across *both*
controllers by tag, and the whole chain is pushed in one go:

```python
--8<-- "docs/examples/tutorial.py:look"
```

- The posts glow ivory. Each beam scrolls the Rainbow palette (11)
  under white glitter, and `offsets("global_stagger")` starts each
  beam's rainbow a little further along than the last, across both
  controllers, so the colors roll the length of the pergola instead of
  every beam showing the same thing.
- `inst.fx.Glitter(speed=60)` is the Glitter effect with its speed set.
  Each controller turns it into its own effect id, so it works even if
  their firmware numbers effects differently.
- `Colors` holds WLED-ready named colors: the basic primaries plus the
  ~950 names from the xkcd color survey. See
  [Building looks](guides/looks.md).
- Only the fields you set are sent, not the whole state. Each controller
  gets one request with just its own segments.

Didn't like it? `await inst.revert()` steps every controller back.

## 8. Keep it

```python
--8<-- "docs/examples/tutorial.py:keep"
```

[`sync_save()`][wled_conductor.installation.Installation.sync_save] saves
the look as a WLED preset under **the same id on every controller**, so
the preset also works from the WLED app, a physical button or a
schedule. The layout name is prefixed by default, and the save is
recorded so you can [backfill](guides/presets-palettes.md#bring-a-new-controller-up-to-date)
a controller you add later.

## Next session

Everything you set up lives in `~/.wled_conductor/`, so the next session
starts with one line:

```python
--8<-- "docs/examples/tutorial.py:reconnect"
```

Each controller remembers which layout was last applied to it. When
you connect, wled-conductor checks that layout against the controller's
live segments: if they still have its bounds and names, the names work
straight away. If something changed them in between (the WLED app, a
playlist, a preset loaded elsewhere), that controller's names stay empty
until you call `set_layout()`, and
[`layout_drift()`](concepts/drift.md) shows what changed.

## Where to go from here

- **[Building looks](guides/looks.md):** colors, effects, palettes,
  offsets and transitions.
- **[Working with layouts](guides/layouts.md):** overlays, custom spans,
  and different layouts per controller.
- **[Selecting segments](concepts/selectors.md):** every way to pick
  segments, and how they combine.
- **[Day-to-day operation](guides/operations.md):** drift, undo, offline
  controllers, and editing the config by hand.
