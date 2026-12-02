# Presets and palettes

Save looks so they can be recalled from anywhere, and share custom
palettes so every controller can use them. Why these need care with
more than one controller is explained in
[Palettes and presets](../concepts/palettes-presets.md).

## Save a look everywhere

```python
--8<-- "docs/examples/sharing.py:save"
```

[`sync_save()`][wled_conductor.installation.Installation.sync_save]
saves under one id on every controller: the lowest id free everywhere,
or the lowest free id in a range you give, skipping ids already recorded
as synced. The name is prefixed with the
current layout unless `prepend_layout=False`. Anything queued in the
chain is pushed as part of the save, which is why
`seg(...).sync_save(...)` works.

Other options:

- `overwrite=True` with an `id` replaces an existing preset. With a
  range, it fills forward through ids not yet recorded as synced, so
  rerunning a show script rewrites the same block.
- `save_brightness=True` stores master brightness in the preset.
- `ctrl_names=[...]` saves to some controllers only.

## Recall a preset

```python
--8<-- "docs/examples/sharing.py:recall"
```

Presets are ordinary WLED presets, so the WLED app, a button, a playlist
or a schedule can load them too. Because the id is the same everywhere,
loading it on every controller recalls the whole look.

Recalling it from Python also puts back the layout it was saved on, so
segment names and tags follow it straight away, with no `set_layout()`
call. wled-conductor doesn't see a preset loaded from the
WLED app or a playlist, so the layout isn't updated then.

## Cycle presets with a playlist

A WLED playlist steps through presets on a timer, on the controller
itself, so it keeps going with no Python running. Save the looks first,
then a playlist of their ids:

```python
--8<-- "docs/examples/sharing.py:playlist"
```

[`sync_save_playlist()`][wled_conductor.installation.Installation.sync_save_playlist]
saves the playlist under one id on every controller, choosing the id the
way `sync_save()` does. `dur` and `transition` are in 100 ms units, as
one value for every preset or a list with one per preset. `repeat=0`
loops forever; a count plays the list that many times and then loads the
`end` preset. Each preset in the playlist must already exist on every
controller, and should be a synced one: each controller plays its own
preset under each id.

Saving also starts the playlist, on every controller at once. Each
controller then times it with its own clock, so over hours they drift
apart a little. Loading the playlist's preset on every controller starts
them in step again. To try a playlist without saving it, start it
directly with `state(playlist={"ps": [4, 20], "dur": 600})`.

## Bring a new controller up to date

When a controller joins later, it has none of the synced presets.
[`sync_coverage()`][wled_conductor.installation.Installation.sync_coverage]
lists what's missing, and `ctrl_names` writes into the existing id on
just the new controller:

```python
--8<-- "docs/examples/sharing.py:backfill"
```

Recreate the look on the new controller first (here, as a stand-in, just
turning it on), then save with the existing id, `overwrite=True` and
`ctrl_names`. The write joins that id's record.
[`clear_synced_store()`][wled_conductor.installation.Installation.clear_synced_store]
forgets records for a range, for a clean redo.

## Share a custom palette

Build a gradient from named colors and push it to every controller,
then use it by name:

```python
--8<-- "docs/examples/sharing.py:push"
```

[`build_custom_palette_stops()`][wled_conductor.palette_sync.build_custom_palette_stops]
takes `(position, color)` pairs, positions 0–255, up to 18 stops, and
always ends the gradient at 255.
[`push_palette()`][wled_conductor.installation.Installation.push_palette]
writes the same slot on every controller: the lowest one free on all of
them, or `slot=`. Each controller's id for that slot can differ (200 on
WLED 16.0 is 255 before), so use the palette by name, never by id.
Pushing the same name again replaces the palette in place. A
controller without room fails on its own and is listed in
`result["failed"]`; the rest still get the palette.

### From WLED's palette editor

If you'd rather design palettes in WLED's own editor (`/cpal.htm`) on
one controller, copy the result to the others in the same slot, and
give it a name:

```python
--8<-- "docs/examples/sharing.py:propagate"
```

[`propagate_palette()`][wled_conductor.installation.Installation.propagate_palette]
re-reads the source controller's palettes first, since a palette made in
the browser is new to this session. Without `name=`, the palette keeps
its slot name (`Custom1`).

### In a notebook

[`palette_builder()`][wled_conductor.installation.Installation.palette_builder]
is an editor in a notebook cell: a slider and a named-color picker per
stop, a live preview, and a button that pushes to the installation.
It needs the `widgets` extra.

```python
--8<-- "docs/examples/sharing.py:builder"
```

## Check which palettes are shared

After p2 joins, it has none of the custom palettes. `show()` on the
installation's palettes draws each gradient as a color strip, with its
id, name, kind and sync status, and which controllers have it:

```python
--8<-- "docs/examples/sharing.py:check_palettes"
```

Controllers holding the same gradient share a row. Where they agree on
a value, the row shows it once; where they don't, it shows each
controller's on its own line, like `p0: 199` over `p1: 254` for a
palette in slot 1 on WLED 16.0 and 0.15. Controllers that agree share
a line (`p0, p2: 200`). A synced palette's row also shows the name
WLED's own UI lists it under (`~ Custom 0 ~`).

| Status | Means |
|---|---|
| `synced` | Every controller has it, and for a custom palette the [synced-palette store](../concepts/data.md#synced-presets-and-palettes) records it on each. |
| `partial` | Some controllers lack it, or the store records it on only some. |
| `unsynced` | A custom palette the store records nowhere, such as one made in WLED's editor. |

A row's note flags a name that reaches a different gradient on another
controller, and says where (`Custom1 differs on p1`): two controllers'
own `Custom1`s, or a synced palette since edited in WLED on one of
them. The same gradient made by hand on two controllers is one row.
`report()` returns the same rows as data, and both take `kind=`,
`status=` and palettes by name.

### Fix one

A custom palette that isn't one synced gradient on every controller you
select doesn't fail silently. Where a controller lacks it,
[`seg()`][wled_conductor.installation.Installation.seg] and
[`pal()`][wled_conductor.installation.Installation.pal] raise, and the
error carries the commands that fix it; the report's `fix` column
shows the same commands on the palette's row:

```python
--8<-- "docs/examples/sharing.py:fix_palettes"
```

Where every selected controller has the palette but it's a different
gradient on some, or the same one not synced on all, the call still
queues it and warns with the fix. Only the controllers the call
selects count: a palette on just p0 and p1 is fine for a call that
selects only their segments.

The fix copies the gradient synced on the most controllers, with
[`propagate_palette()`][wled_conductor.installation.Installation.propagate_palette],
into its slot on the rest. If a controller's slot holds another
palette, a step first moves that one out of the way: a palette made in
WLED's editor goes to the lowest slot free everywhere, so every
controller gets a copy (that step is optional), and a synced one moves
to a free slot on that controller, keeping its name. Built-in palettes
need no fix; a controller whose firmware lacks one just raises.

## Related

- [Palettes and presets](../concepts/palettes-presets.md): slots, ids,
  firmware differences, and limits
- [Your data on disk](../concepts/data.md#synced-presets-and-palettes)
- API: [`sync_save()`][wled_conductor.installation.Installation.sync_save],
  [`sync_save_playlist()`][wled_conductor.installation.Installation.sync_save_playlist],
  [`push_palette()`][wled_conductor.installation.Installation.push_palette],
  [`palette_sync`][wled_conductor.palette_sync]
