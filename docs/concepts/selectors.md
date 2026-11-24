# Selecting segments

Most of what you do is "change *these* segments": the beams, the posts
by the street, every other string. Selectors say which ones. They're
shared by [`seg()`][wled_conductor.installation.Installation.seg],
[`eff()`][wled_conductor.installation.Installation.eff],
[`pal()`][wled_conductor.installation.Installation.pal],
[`speed()`][wled_conductor.installation.Installation.speed],
[`primary()`][wled_conductor.installation.Installation.primary] and
friends, [`offsets()`][wled_conductor.installation.Installation.offsets],
and [`add_tag_where()`][wled_conductor.installation.Installation.add_tag_where],
and they work across every controller at once.

## The selectors

| Selector | Matches | Example |
|---|---|---|
| `seg_kwd` | Names containing a substring, or any of a list of substrings | `seg_kwd="beam"`, `seg_kwd=["s0_", "s3_"]` |
| `seg_tags` + `tag_mode` | Segments carrying any (`"any"`, the default) or all (`"all"`) of the tags | `seg_tags=["street", "post"], tag_mode="all"` |
| `where_tags` | A boolean expression over tags | `where_tags="(post \| beam) & !street"` |
| `exclude_kwd` | Removes names containing a substring | `exclude_kwd="overlay"` |
| `seg_id` | Per-controller segment selection, used only when no other selector is given | `seg_id="odd"` |

**Selectors combine with AND.** Each one narrows the same set of named
segments:

```python
inst.seg(seg_kwd="beam", where_tags="street", bri=255)  # beams that are also on the street
```

With no selector at all, a call applies to every segment on every
controller.

A selector that matches nothing changes nothing, and doesn't raise.
To check one before using it,
[`select()`][wled_conductor.installation.Installation.select] takes the
same selectors and returns the names they match, without queuing
anything. It resolves them the same way the calls above do, so the
preview is exactly what a call would change:

```python
inst.select(seg_kwd="beam", where_tags="street")  # ['p0_s0_beam', 'p0_s1_beam']
```

## Names

Named segments come from the applied [layout](layouts.md). Matching is
by plain substring, which works well with the generated
`<controller>_s<string>_<part>` names:

| `seg_kwd` | Matches |
|---|---|
| `"beam"` | every beam, on every controller |
| `"p1_"` | everything on controller `p1` |
| `"_s2_"` | string 2 on every controller |
| `"p0_s0_beam"` | exactly one segment, plus its overlay if one exists |

Substrings are blunt: `"beam"` also matches `p0_s0_beam_overlay`. When
that matters, use tags.

## Tags

Tags are labels on named segments. They exist only in wled-conductor and
are never sent to WLED. A segment gets them from four places:

1. **Its name.** Every underscore-separated piece of the name becomes a
   tag, and the `s<N>` piece also adds `even` or `odd`. `p1_s2_beam` is
   tagged `p1`, `s2`, `beam`, `even`. These are written into the config
   when a layout is generated or planned.
2. **Its role in the layout.** Generated and planned layouts tag
   segments `primary` or `overlay`.
3. **You, persistently.**
   [`tag(name, ..., persist=True)`][wled_conductor.installation.Installation.tag]
   and `add_tag_where(..., persist=True)` write tags into the config
   entry of the layout that's active on that controller.
4. **You, for this session.** Without `persist`, a tag lasts until the
   segment's name stops being live (for example, after switching to a
   layout that doesn't have it).

After the [tutorial](../getting-started.md#6-tag) tags the street-side
strings:

```python
--8<-- "docs/examples/concepts.py:tags_for"
```

!!! note "`untag()` and declared tags"
    Tags written in the config are re-merged whenever names are rebuilt,
    at every `sync()`. A plain `untag()` of such a tag only lasts until
    then; use `untag(..., persist=True)` to remove it from the config.

## Tag queries

`where_tags` is a small boolean language over a segment's tags:

| Syntax | Meaning |
|---|---|
| `beam` | carries the tag `beam` |
| `!overlay` | doesn't carry `overlay` |
| `post & street` | both |
| `s0 \| s3` | either |
| `(post \| beam) & !street` | grouping with parentheses |

`!` binds tightest, then `&`, then `|`, like Python's `not`/`and`/`or`.
An unknown tag isn't an error; it just matches nothing. A malformed
expression raises
[`TagQuerySyntaxError`][wled_conductor.tag_query.TagQuerySyntaxError]
with the position of the problem.

`where_tags` can express everything `seg_tags`/`tag_mode` can, plus
negation and nesting. Reach for `seg_tags` when a flat list is enough.

## Per-controller selection: `seg_id`

`seg_id` works at the controller level, with
[`Device`][wled_conductor.device.Device]'s rules. It's applied on every
controller, and only when no other selector is given:

| `seg_id` | Selects, on each controller |
|---|---|
| `None` | every segment |
| `3`, `[0, 2]` | those segment ids |
| `"even"`, `"odd"` | segments with an even or odd **segment id** |
| `"grp_2"` | segments whose grouping (`grp`) is 2 |
| `"p0_s0_beam"`, `[...]` | those named segments (on a single `Device`) |

!!! warning "`seg_id="even"` is not the `even` tag"
    `seg_id="even"` picks even *segment ids* on each controller (0, 2,
    4, ...), whatever the segments are. The `even` **tag** marks segments
    on even-numbered *strings*. In the `boundary` layout, where each
    string has two segments, those are very different sets. To select
    by string, use `where_tags="even"`.

## Related

- [Addressing segments](../guides/addressing.md): selector recipes
- [Layouts and boundaries](layouts.md): where names come from
- API: [`Installation.seg()`][wled_conductor.installation.Installation.seg],
  [`tag_query`][wled_conductor.tag_query]
