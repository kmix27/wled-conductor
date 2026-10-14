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
inst.seg(where_tags="post", bri=180).seg(where_tags="beam", fx=2).bri(200)
```

The model remembers which fields you changed, not just their values. A
later call that sets the same field on the same segment wins, and a call
that sets a field to the value it already has is dropped from the push.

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

Every push prints the command it sent, for example
`Device @192.0.2.10 ran command: {'seg': [...]}`, so you can see exactly
what went over the wire.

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
