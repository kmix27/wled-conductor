# Day-to-day operation

Running an installation over weeks and months: noticing when things
change, undoing mistakes, and coping with controllers that are offline,
replaced or reconfigured.

## Check for drift

After the WLED app, a button or a power cut has had its way, check
whether every controller still has the layout you applied:

```python
--8<-- "docs/examples/operations.py:drift"
```

Each line is a field that differs, with the layout's value first and
the live value second. Here, someone set grouping on one beam: that's
the drift. The offsets the tutorial set on purpose are listed as
`[info]`, since they belong to the look, not the layout.
[Drift](../concepts/drift.md) explains the report and its verdicts.

To put the layout back, re-apply it:

```python
--8<-- "docs/examples/operations.py:reapply"
```

## See everything that changed on a controller

`layout_drift()` covers structure only. To see effect, color and
palette changes too, ask one controller what changed since this session
last knew its state:

```python
--8<-- "docs/examples/operations.py:changes_since"
```

## Undo

Every controller keeps its last 50 states.
[`revert()`][wled_conductor.installation.Installation.revert] steps them
all back together:

```python
--8<-- "docs/examples/operations.py:undo"
```

A revert is itself recorded, so a second `revert()` undoes the first.
Use `revert(steps=n)` to go further back.

## Bring back an earlier look

`revert()` only reaches back through this session. To recover any look
you pushed, even days ago or one whose `sync_save()` didn't take, find
it in the push log and replay it:

```python
--8<-- "docs/examples/operations.py:recover"
```

Each line is one push, numbered back from the newest. Queue the one you
want with [`replay()`][wled_conductor.installation.Installation.replay],
then push it, or save it as a preset straight away:

```python
--8<-- "docs/examples/operations.py:replay"
```

[The push log](../concepts/sync.md#the-push-log) explains what's
recorded.

## Refresh from the hardware

The local model only changes when you change it. To pick up changes made
elsewhere before building on them, re-read every controller:

```python
await inst.status_update()
```

This replaces the model with what's live, and discards anything staged
but not yet synced.

## Offline controllers

`load()` retries a controller that doesn't answer, then carries on
without it. The installation works with the controllers it has:
selectors simply don't match the missing controller's segments, and
`sync()` doesn't try to reach it.

```python
inst = await Installation.load("pergola")
print(inst.failed)   # {'p1': WLEDConnectionError(...)} when p1 is down
```

To leave a controller out on purpose, for the season or while it's being
rewired, set `"enabled": false` on it in the config. It stays in the
file, with its layouts, and isn't contacted.

## After editing the config by hand

The config file is meant for hand editing. If you edit it while an
installation is loaded, wled-conductor won't overwrite your edit: the
next write (`save_cfg()`, `tag(..., persist=True)`) raises
[`ConfigChangedOnDisk`][wled_conductor.config.ConfigChangedOnDisk].
Reload to pick up your edit, then redo the change:

```python
--8<-- "docs/examples/operations.py:hand_edit"
```

Every write keeps the previous version in
`~/.wled_conductor/installations/.history/`, so a bad edit is easy to
roll back by hand.

## Replacing a controller

Recorded boundaries belong to the hardware (its MAC address), not to the
name in your config. After swapping in a new board for the same strings,
point the config at the new IP, then carry the old board's boundaries
over:

```python
inst.boundaries.find_by_name("p1")  # every record under the name p1, old and new
inst.boundaries.rekey("mac:aabbccddeeff", inst.p1.device_identity)
await inst.set_layout("boundary").sync()
```

`mark_boundary()` warns when it notices a name now answering from
different hardware, as a reminder.

## Related

- [Drift](../concepts/drift.md)
- [Queue, sync and history](../concepts/sync.md)
- [Your data on disk](../concepts/data.md)
