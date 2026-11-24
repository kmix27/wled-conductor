# Addressing segments

How to point a change at exactly the segments you mean. The rules
behind these recipes are in [Selecting segments](../concepts/selectors.md).

Every selector below also works with
[`select()`][wled_conductor.installation.Installation.select], which
returns the names a selector matches and changes nothing. Each recipe
previews its selectors that way first.

## By name

`seg_kwd` matches names containing a substring, or any of a list of
substrings. `exclude_kwd` removes names containing a substring:

```python
--8<-- "docs/examples/guides.py:by_name"
```

The generated names (`<controller>_s<string>_<part>`) make substrings
useful on their own: `"p1_"` is a whole controller, `"_s0_"` is the
first string on every controller.

## By tag

`seg_tags` matches any of a list of tags, or all of them with
`tag_mode="all"`. `where_tags` takes a full boolean expression:

```python
--8<-- "docs/examples/guides.py:by_tag"
```

Selectors combine with AND, so `seg(seg_kwd="beam", where_tags="street")`
means beams that are also tagged `street`.

!!! tip "Strings vs segment ids"
    `where_tags="even"` selects segments on even-numbered **strings**.
    `seg_id="even"` selects even **segment ids** on each controller,
    which is a different set once strings are split into parts.

## Add and remove tags

```python
--8<-- "docs/examples/guides.py:tagging"
```

- Without `persist`, a tag lasts for this session, as long as the
  segment's name is live.
- `persist=True` writes the tag into the config, on that segment's entry
  in the controller's active layout. The installation must be backed by
  a file (`Installation.load()`, or `save_cfg()` once).
- [`add_tag_where()`][wled_conductor.installation.Installation.add_tag_where]
  tags every segment a selector matches, in one write.
- [`rebuild_stem_tags()`][wled_conductor.installation.Installation.rebuild_stem_tags]
  re-derives name tags for every config entry, for example after you
  rename segments by hand.

## One controller at a time

Each controller is an attribute of the installation, a
[`Device`][wled_conductor.device.Device] with its own setters. They
queue into the same pending changes, so `inst.sync()` pushes them along
with everything else:

```python
--8<-- "docs/examples/guides.py:per_controller"
```

`Device` setters take a `seg_id` selector: a segment id or list of ids,
`"even"`/`"odd"` segment ids, `"grp_<n>"` for a grouping value, or names
from the active layout. The installation's `seg_id` is the same selector
applied on every controller, which is what `select(seg_id=...)`
previews. Reach for this when a change genuinely belongs
to one controller; for anything that spans controllers, use the
installation's selectors.

## Related

- [Selecting segments](../concepts/selectors.md): every selector, and
  how tags are assigned
- [Building looks](looks.md)
- API: [`Installation.seg()`][wled_conductor.installation.Installation.seg],
  [`Installation.select()`][wled_conductor.installation.Installation.select],
  [`Installation.tag()`][wled_conductor.installation.Installation.tag],
  [`Device.set_seg_kwargs()`][wled_conductor.device.Device.set_seg_kwargs]
