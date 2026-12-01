# Your data on disk

wled-conductor keeps everything it knows in one directory,
`~/.wled_conductor/`. None of it lives on the controllers except what
WLED itself stores (segments, presets, palettes), and none of it lives
in the package.

```text
~/.wled_conductor/
├── installations/
│   ├── pergola.json             # the installation config (yours to edit)
│   └── .history/pergola/        # the last 20 versions of it
├── boundary_indices.json        # recorded boundaries
├── device_state.json            # which layout was applied to each controller
├── synced_presets.json          # presets written by sync_save()
├── synced_palettes.json         # palettes written by push_palette()
├── push_log/pergola/            # every look pushed, one file per day (safe to delete)
├── recordings/pergola/          # recorded streams, one directory each (safe to delete)
└── palette_index.json           # cached palette data (safe to delete)
```

## Who's in charge

**The installation config is the source of truth** for everything you
authored: controllers, IPs, layouts, segment names and persisted tags.
The other files record what was *learned* (boundaries, palette data) or
*done* (applied layouts, synced presets and palettes). They never modify
the config, and nothing flows back from the controllers into it: if a
segment is renamed in the WLED app, the config's name wins at the next
`set_layout()`.

## The installation config

One JSON file per installation, written by
[`InstallationConfig.save()`][wled_conductor.config.InstallationConfig.save]
or [`Installation.save_cfg()`][wled_conductor.installation.Installation.save_cfg]
and read by [`Installation.load()`][wled_conductor.installation.Installation.load].
Each layout entry sits on one line, so the file stays readable:

```json
{
  "schema": 1,
  "controllers": {
    "p0": {
      "ip": "192.0.2.10",
      "named_segments": {
        "boundary": [
          {"name": "p0_s0_post", "id": 0, "start": 0, "stop": 40, "rev": false, "mi": false, "bm": 0, "tags": ["even", "p0", "post", "primary", "s0", "street"]},
          {"name": "p0_s0_beam", "id": 1, "start": 40, "stop": 100, "rev": false, "mi": false, "bm": 0, "tags": ["beam", "even", "p0", "primary", "s0", "street"]}
        ]
      }
    },
    "p2": {"ip": "192.0.2.12", "enabled": false}
  }
}
```

It's meant to be edited by hand:

- **Add or change entries** freely. An entry is a name, any
  [`Segment`][wled_conductor.models.Segment] fields, and optional `tags`.
  An unknown key on an entry is an error that names the file, controller,
  layout and entry, so a typo like `"strat"` can't silently become a
  missing field.
- **Keep your own notes.** Unknown keys on a controller or at the top
  level are kept as they are.
- **Park a controller** with `"enabled": false`. It stays in the file
  but isn't contacted.

### Safe writes

Every write by wled-conductor is atomic and archives the version it
replaces under `.history/<name>/` (the newest 20 are kept). If the file
changed on disk since it was loaded, for example because you edited it
in another window, a write is refused with
[`ConfigChangedOnDisk`][wled_conductor.config.ConfigChangedOnDisk]
rather than overwriting your edit. Reload, then redo the change; see
[Day-to-day operation](../guides/operations.md#after-editing-the-config-by-hand).
Pass `overwrite=True` to replace it deliberately (the replaced version
still goes to history).

### From a dict, and back

[`Installation.create()`][wled_conductor.installation.Installation.create]
accepts the same structure as a Python dict, with
`(name, Segment(...), {tags})` tuples as entries. That's handy for
quick experiments; `save_cfg("name")` turns such an installation into a
file. [`print_cfg()`][wled_conductor.installation.Installation.print_cfg]
prints the config back as pasteable Python.

## Boundaries

`boundary_indices.json` holds every boundary you've marked, grouped by
controller and then by physical output (`"pin:16"`). Controllers are
identified by MAC address (or IP if the MAC is unknown), not by the name
in your config, so renaming a controller in the config doesn't lose its
boundaries. If you replace a controller's hardware, carry its records to
the new board with
[`BoundaryIndexStore.rekey()`][wled_conductor.boundary_finder.BoundaryIndexStore.rekey];
`mark_boundary()` warns when it notices a name now answering from
different hardware.

## Applied layouts

`device_state.json` records, per controller, the last layout pushed and
exactly which segments were sent, plus a log of the last 20 pushes. It's
written only after a successful push that applied a layout. This is
what lets a new session know which layout each controller is on
(`Device.active_layout`), and what [drift](drift.md) is measured
against. When the live segments still match it, a new session also
loads that layout's segment names, so you can address segments without
calling `set_layout()` first.

## Synced presets and palettes

`synced_presets.json` and `synced_palettes.json` record each
`sync_save()` and `push_palette()` write, per preset id or palette slot
and per controller. A preset's record also holds the layout each
controller was on when it was saved, which loading the preset restores.
A palette's record holds its name, which is how `inst.palettes` names
custom palettes.
Each file is shared by all your installations, keyed by controller
hardware, so an installation only reads and clears its own controllers'
records. A preset at id 30 on one installation's controllers doesn't
take id 30 on another's, and two installations open in one notebook
don't overwrite each other's saves.
They power [`sync_coverage()`][wled_conductor.installation.Installation.sync_coverage].
[`clear_synced_store()`][wled_conductor.installation.Installation.clear_synced_store]
forgets preset records without touching the controllers.

## Push log

`push_log/<installation>/` holds one file per day, with a row for every
look an installation pushed: each controller's full resulting state,
plus a one-line summary by effect and palette name. It's what
[`push_log()`][wled_conductor.installation.Installation.push_log] lists
and [`replay()`][wled_conductor.installation.Installation.replay]
restores; see [the push log](sync.md#the-push-log). Nothing else reads
it, so old days are safe to delete.

## Recordings

`recordings/<installation>/` holds one directory per recording made
with [`ViewStream.record()`][wled_conductor.live_stream.ViewStream.record]
or [`record_view()`][wled_conductor.installation.Installation.record_view]:
the frames, and the look that produced them. A recording can go in a
folder of its own instead (`folder=`), under the installation's or
anywhere else. Every folder of recordings has an `index.jsonl`, one row
per recording in it, from which `repeat` counts earlier recordings of
the same look in that folder. See [Record it](../guides/live-view.md#record-it).
Nothing in the package depends on them, so they're safe to delete,
one recording or a whole folder at a time; delete a folder's
`index.jsonl` too and it's rebuilt from what's left.

## Palette cache

`palette_index.json` caches each controller's palette data, so
reconnecting doesn't re-download every palette. It's a pure cache:
deleting it only makes the next connection slower.

## Moving it

Every store takes an explicit path when you need one, for example for
tests or for keeping two setups apart:

```python
from pathlib import Path

inst = await Installation.load(
    "pergola",
    boundary_store_path=Path("/tmp/boundaries.json"),
    device_state_path=Path("/tmp/device_state.json"),
    push_log_dir=Path("/tmp/push_log"),
    recording_dir=Path("/tmp/recordings"),
)
```

## Related

- [Getting started](../getting-started.md#2-connect)
- [Day-to-day operation](../guides/operations.md)
- API: [`config`][wled_conductor.config],
  [`device_state`][wled_conductor.device_state],
  [`boundary_finder`][wled_conductor.boundary_finder]
