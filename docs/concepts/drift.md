# Drift

Your controllers don't only change when you change them. Someone nudges
a segment in the WLED app, a physical button loads a preset, a
controller reboots without a boot preset. **Drift** is the difference
between what's live on the hardware and what you applied, and
wled-conductor can tell you exactly what it is.

## Checking a layout

[`layout_drift()`][wled_conductor.installation.Installation.layout_drift]
reads every controller once, compares each live segment with the layout
it should be showing, and reports the differences. It's read-only:
nothing is pushed, and the local model isn't touched.

Say someone changed the grouping of one of `p1`'s beams in the WLED app,
after the [tutorial](../getting-started.md#7-make-a-look)'s look:

```python
--8<-- "docs/examples/operations.py:drift"
```

Two kinds of row show up:

- **`grp: 1 -> 3 [drift]`** on `p1_s2_beam` is the out-of-band edit, and
  the only thing that makes the report `DRIFT`.
- **`of: 0 -> 30 [info]`**, and so on, are the offsets the tutorial set
  on purpose with `offsets("global_stagger")`. Offsets belong to the
  look, so they're listed for reference but never count as drift. A
  layout can own them instead: set a nonzero `of` in the layout entry
  (for example `LayoutPlan.segment(..., of=8)`), and a different live
  offset is then drift.

The report is also data. Each entry name maps to a
[`SegmentDiff`][wled_conductor.segment_diff.SegmentDiff] of per-field
records:

```python
--8<-- "docs/examples/operations.py:drift_fields"
```

A layout comparison is **structure only**: geometry, the structural
fields and the name. Effects, colors and palettes aren't part of a
layout, so they never show up here; use
[`changes_since()`](#what-changed-on-one-controller) for those.

### Which layout is compared

`layout_drift()` picks the layout for each controller in this order, and
the report says which (`source`):

1. `layout_name`, if you pass one (`explicit`).
2. The layout last applied: this session (`active`) or recorded by an
   earlier session (`stored`). See
   [Your data on disk](data.md#applied-layouts).
3. Otherwise, the registered layout whose geometry fits best
   (`inferred`), or `unmatched` with ranked candidates.

### Two questions about the applied layout

When the layout compared is the one that was applied, the report
answers two separate questions:

- **Did the device drift?** Live segments vs exactly what was pushed.
- **Did the config change since?** What was pushed vs the layout in the
  config file now, for example after editing an entry by hand
  (`cfg_changes`, `cfg_added`, `cfg_removed`, or `layout_in_cfg=False`
  if the layout was renamed or removed).

`report.matches` is true only when neither has differences.

### Fixing drift

Re-apply the layout. It resends every structural field, so the
out-of-band grouping and the deliberate offsets both go back to the
layout's values:

```python
--8<-- "docs/examples/operations.py:reapply"
```

## What changed on one controller

[`Device.changes_since()`][wled_conductor.device.Device.changes_since]
compares *everything* that renders, including effects, parameters,
palettes and colors, between now and a reference. By default the
reference is the local model, which is "what this session last knew":

```python
--8<-- "docs/examples/operations.py:changes_since"
```

Pass a [`Device.snapshot()`][wled_conductor.device.Device.snapshot] (or
a `state_history` entry) to compare against a specific moment instead.

## Verdicts

Not every difference is a problem. Each field difference carries a
[`Verdict`][wled_conductor.segment_diff.Verdict] saying what it
*means*, from harmless to disqualifying:

| Verdict | Meaning | Example |
|---|---|---|
| `IGNORE` | Differs, but nothing visible changes | a speed setting on an effect that has no speed |
| `INFO` | Worth showing, never makes two things unequal | a field the firmware doesn't report |
| `PER_DEVICE` | Legitimate per-controller tuning | segment brightness |
| `UNRESOLVED` | Can't tell whether the values mean the same thing | a custom palette compared across controllers, not shared with `push_palette()` |
| `DRIFT` | Probably changed outside wled-conductor | the grouping edit above |
| `BLOCK` | Not the same segment at all | its start or stop moved |

The verdict depends on context. A dormant parameter (one the running
effect doesn't use, per WLED's own effect metadata) is `IGNORE`, but
only when the metadata positively says so. A color slot the effect
doesn't declare still counts under a palette built from the segment's
colors (`* Color 1`, `* Colors 1&2`, `* Color Gradient`, `* Colors
Only`), since the palette draws from it. Missing information never
hides a difference, because a false alarm is visible and a false "all
clear" is not.

## Related

- [Layouts and boundaries](layouts.md): what a layout includes
- [Day-to-day operation](../guides/operations.md)
- API: [`layout_drift()`][wled_conductor.installation.Installation.layout_drift],
  [`LayoutDriftReport`][wled_conductor.segment_diff.LayoutDriftReport],
  [`segment_diff`][wled_conductor.segment_diff]
