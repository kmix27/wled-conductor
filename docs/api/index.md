# API reference

Every public class and function, generated from the source. If you're
new, start with [Getting started](../getting-started.md); these pages
are for looking things up.

## Where to look

| You want to... | Start at |
|---|---|
| Connect, build a look, switch layouts, save presets | [`Installation`](installation.md) |
| Work with one controller | [`Device`](device.md) |
| Set an effect and its parameters by name | [Effect classes](effects.md) |
| Look up an effect's parameters and firmware support | [Effect reference](effect_defs.md) |
| Set a palette by name | [Palettes](palettes.md), [palette reference](palette_defs.md) |
| Know every segment or state field, with ranges | [`Segment` and `State`](models.md) |
| Pick or define colors | [`Colors`](named_colors.md), [`Color`](colors.md) |
| Read or edit the config in code | [`InstallationConfig`](config.md) |
| Author a custom layout | [`LayoutPlan`](layout_plan.md) |
| Understand a drift report | [`segment_diff`](segment_diff.md) |
| Parse a tag query yourself | [`tag_query`](tag_query.md) |

## Everything else

- **Stores** keep what wled-conductor learns and does, under
  `~/.wled_conductor/` (see [Your data on disk](../concepts/data.md)):
  [boundaries](boundary_finder.md), [applied layouts](device_state.md),
  [palette cache](palette_index.md), [synced palettes](palette_sync.md),
  [synced presets](preset_sync.md).
- **Notebook widgets:** [boundary slider](boundary_slider.md),
  [palette builder](palette_builder.md). Both need the `widgets` extra.
- **Utilities:** [constants](const.md), [logging](log.md), [async helpers](async.md),
  [effect metadata parsing](parse_effect_metadata.md).

Every name in `wled_conductor`'s top level is importable directly:
`from wled_conductor import Installation, Colors, Segment`.
