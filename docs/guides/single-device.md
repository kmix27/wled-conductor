# One controller

Nothing in wled-conductor requires more than one controller. A single
board driving several strings benefits from the same things: named
parts, layouts you can switch, tags, drift checks and presets.

## As an installation

An installation with one controller works exactly like the multi-
controller examples. Here's the whole setup for one controller wired
like one side of the pergola:

```python
--8<-- "docs/examples/single.py:installation"
```

This is the recommended way to work even with one controller. You get
the config file, boundaries, layouts and tags, and adding a second
controller later is one more entry in the config.

## Driving a `Device` directly

[`Device`][wled_conductor.device.Device] is the layer underneath: one
controller, its typed state, and setters that queue changes for one
`update()`. Use it for quick scripts, or when you don't need names and
layouts:

```python
--8<-- "docs/examples/single.py:device"
```

`Device` setters select segments with `seg_id`: an id or list of ids,
`"even"`/`"odd"` ids, `"grp_<n>"`, or names from the active layout.
[`set_seg_kwargs()`][wled_conductor.device.Device.set_seg_kwargs] and
[`set_state_kwargs()`][wled_conductor.device.Device.set_state_kwargs]
take any segment or state field.

## Related

- [Getting started](../getting-started.md): the full walk-through
- [Addressing segments](addressing.md)
- API: [`Device`][wled_conductor.device.Device]
