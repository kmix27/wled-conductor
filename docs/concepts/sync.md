# Queue, sync and history

Changing lights is a two-step affair: describe the changes, then push
them. Keeping these apart is what lets one line of Python fan out into
the right request for each controller.

## Queue

Calls like [`seg()`][wled_conductor.installation.Installation.seg],
[`state()`][wled_conductor.installation.Installation.state],
[`bri()`][wled_conductor.installation.Installation.bri],
[`offsets()`][wled_conductor.installation.Installation.offsets] and
[`set_layout()`][wled_conductor.installation.Installation.set_layout]
never touch the network. They update each controller's local model of
its state and return the installation, so they chain:

```python
# Queue three changes locally; nothing is sent yet:
# - posts: segment brightness 180
# - beams: effect 2 (Breathe)
# - every segment: palette 39 (Autumn)
inst.seg(where_tags="post", bri=180).seg(where_tags="beam", fx=2).pal(39)
```

The model remembers which fields you set, and `sync()` sends exactly
those, never the whole state. A field you set is sent even if the
controller already has that value. When two calls set the same field on
the same segment, the later one wins:

```python
# Both calls set the posts' segment brightness; 200 is what's sent.
inst.seg(where_tags="post", bri=180).seg(where_tags="post", bri=200)
```

Segment brightness and master brightness are different fields, so they
don't override each other. Segment brightness scales within the
controller's master brightness, and both are sent:

```python
# p0 receives {'seg': [{'id': 0, 'bri': 180}, {'id': 2, 'bri': 180}, ...],
#              'bri': 200}
inst.seg(where_tags="post", bri=180).bri(200)
```

A selector that matches no segments queues nothing, silently. If the
active layout has no segments tagged `post`, the chain above sends only
the master `{'bri': 200}`. When a chain pushes less than you expected,
check that the names or tags it selects exist in the layout that's
applied.

!!! note "Order matters for layouts"
    `set_layout()` replaces each controller's segments. Changes already
    queued against the old segments are discarded, so stage the layout
    first and the look after it, in the same chain:
    `inst.set_layout("boundary").seg(where_tags="beam", fx=2).sync()`.

## Sync

[`sync()`][wled_conductor.installation.Installation.sync] sends each
controller one request with its changed fields, to every controller
concurrently, then updates the model from each controller's response.
Pushing to every controller at the same moment keeps animations in step
better than WLED's own UDP sync, which relays between nodes.

### What a push reports

Every push logs the command it sent, for example
`Device @192.0.2.10 ran command: {'seg': [...]}`, so you can see exactly
what went over the wire. The messages go to Python's
[`logging`](https://docs.python.org/3/library/logging.html), under the
`wled_conductor` logger: each command at `DEBUG`, and summaries and
progress, such as `sync_save()`'s "Saved ... to preset id ..." and
`push_palette()`'s "Pushed ...", at `INFO`. Nothing is shown unless you
ask, so a script or a background task stays quiet.

In a notebook, [`show_log()`][wled_conductor.log.show_log] prints them
under the cell as plain lines:

| Call | Shows |
|---|---|
| `show_log()` | every command and every summary |
| `show_log("INFO")` | summaries and progress only |
| `show_log(None)` | nothing again |

Anywhere else, configure the logger as you would any library's, for
example `logging.getLogger("wled_conductor").setLevel(logging.INFO)`
with a handler of your own. Reports and `show()` methods aren't
messages: they print whatever the logging setup.

### When a controller fails

`sync()` waits for every controller to finish, whether it succeeded or
not, before doing anything else:

- A controller whose push failed while a layout was staged rolls back to
  its previous segments, so its names still match what's live. The
  others keep their new layout.
- The first failure (in controller order) is raised as a
  [`WLEDError`](https://github.com/frenck/python-wled) once all pushes
  are done. Any further failures are reported in one `RuntimeWarning`
  naming each controller.

### Loading presets

When the chain loads a WLED preset (`state(ps=...)`) or playlist
(`pl=...`), WLED replies with the state from *before* the preset is
applied. wled-conductor knows this and re-reads the controller's state
after such a push, so the model matches what's lit.

Loading a preset saved by
[`sync_save()`][wled_conductor.installation.Installation.sync_save] also
restores which layout is on: each controller takes on the layout
recorded with the preset, so segment names, tags and
[drift](drift.md) checks follow it as they would after `set_layout()`.
Other presets, and playlists, can change segments in ways
wled-conductor can't see, so they leave the layout as it was;
[`layout_drift()`][wled_conductor.installation.Installation.layout_drift]
notices when the live geometry fits a different layout.

## History

Each controller keeps its last 50 states, newest first, in
`Device.state_history`.
[`revert()`][wled_conductor.installation.Installation.revert] pushes the
state from `steps` entries back, on every controller at once:

```python
await inst.revert()         # back one step
await inst.revert(steps=3)  # back three
```

A revert is itself a new state in the history, so calling `revert()`
twice in a row returns to where you started, like toggling undo.

[`demo_sync(seconds)`][wled_conductor.installation.Installation.demo_sync]
pushes the queued changes, holds them, and reverts, even if you
interrupt it. It's useful for trying a look without committing to it.

### Off the record

Some work shouldn't land on the undo history. The boundary-finding tools
(`ruler_sweep()`, `bisect_boundary()`, `boundary_slider()`) snapshot
the segment first, restore it exactly afterwards, and keep their own
commands out of history. Your own code can do the same with
[`Device.snapshot()`][wled_conductor.device.Device.snapshot] and
[`Device.restore()`][wled_conductor.device.Device.restore].

## The push log

History lives only as long as the Python session, and only goes back 50
states. The push log keeps every look for good: each `sync()` that sends
something (so `sync_save()` and `demo_sync()` too) and each `revert()`
appends a row with every controller's full resulting state, and a
one-line summary naming each effect, with its parameters, and palette.
It's kept under `~/.wled_conductor/push_log/` (see
[Your data on disk](data.md#push-log)).

[`push_log()`][wled_conductor.installation.Installation.push_log] lists
the latest pushes, numbered back from the newest, and
[`replay()`][wled_conductor.installation.Installation.replay] queues
one again:

```python
--8<-- "docs/examples/operations.py:recover"
```

```python
--8<-- "docs/examples/operations.py:replay"
```

`replay()` only queues, like `seg()`, so the look can be adjusted or
saved in the same chain. It puts each controller back on the layout it
had, then sets every segment's effect, parameters, palette, colors and
structural fields as they were. It works across sessions, because rows
name controllers by their hardware, not by config name. Pushes made
directly on a `Device`, such as the boundary tools' scratch writes,
aren't logged.

## Re-reading the hardware

The model only changes when you change it. If something else changes a
controller (the WLED app, a button, a schedule), the model doesn't know.
Three tools look at the hardware, and they differ in what they do with
the answer:

| Call | Reads | Changes the local model? |
|---|---|---|
| [`status_update()`][wled_conductor.installation.Installation.status_update] | every controller | Yes: replaces it, discarding anything staged but not yet synced |
| [`layout_drift()`][wled_conductor.installation.Installation.layout_drift] | every controller | No: reports how live segments differ from the layout |
| [`Device.changes_since()`][wled_conductor.device.Device.changes_since] | one controller | No: reports every field that changed since a snapshot or since the model |

See [Drift](drift.md) for the reports.

## Related

- [How it works](index.md#queue-then-push)
- [Building looks](../guides/looks.md)
- [Day-to-day operation](../guides/operations.md)
