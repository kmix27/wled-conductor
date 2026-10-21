# Glossary

The terms these docs use, in one place. Each links to where it's
explained in depth.

## Active layout

The layout a controller's segment names currently resolve against
(`Device.active_layout`). It's set as soon as a layout is staged and
rolled back if the push fails. Compare [applied layout](#applied-layout).
See [Layouts and boundaries](concepts/layouts.md#which-layout-is-a-controller-on).

## Applied layout

The layout last confirmed pushed to a controller, with exactly what was
sent (`Device.applied_layout`). Recorded on disk, so later sessions know
it; [drift](#drift) is measured against it.

## Blend mode

How a segment's pixels combine with the segments below it (`bm`, WLED
16.0+). Segments composite in ascending id order. Used by
[overlays](#overlay).

## Boundary

A labeled pixel position on a [bus](#bus), marking where one physical
part ends or begins: `post_end` at 39, `beam_start` at 40. Recorded once
per string and used to build [layouts](#layout). See
[Getting started](getting-started.md#3-find-the-boundaries).

## Bus

One physical LED output of a controller: a GPIO pin driving one string,
configured in WLED's LED preferences. A controller's buses sit end to
end in one pixel index. wled-conductor reads buses but never changes
them.

## Config

The installation config: controllers, IPs, layouts and persisted tags,
in `~/.wled_conductor/installations/<name>.json`. The source of truth
for everything you author. See [Your data on disk](concepts/data.md).

## Controller

One board running WLED, at one IP address. Represented by a
[`Device`][wled_conductor.device.Device].

## Custom palette

A palette uploaded to a controller rather than built into its firmware.
WLED gives custom palettes ids but no names, and their numbering depends on
firmware version; `inst.palettes` names them by the name they were
shared under, else by slot (`Custom0`, which WLED's UI shows as
`~ Custom 0 ~`). See
[Palettes and presets](concepts/palettes-presets.md#custom-palettes).

## Drift

A difference between what's live on a controller and what was applied:
for example, a segment edited in the WLED app. See
[Drift](concepts/drift.md).

## Installation

Every controller of one project, treated as one unit with one namespace
of segment names. Represented by
[`Installation`][wled_conductor.installation.Installation].

## Layout

A named plan of segments for one controller: each entry is a name, a
geometry and structural settings, and tags. Generated from boundaries,
planned with a `LayoutPlan`, or written by hand; applied with
`set_layout()`. Layouts carry structure, never appearance. See
[Layouts and boundaries](concepts/layouts.md).

## Named segment

A segment that has a name from the applied layout, such as `p0_s1_beam`.
Names are what selectors match.

## Overlay

A segment covering the same pixels as another, composited on top of it
with a [blend mode](#blend-mode). Tagged `overlay`; the segment beneath
is tagged `primary`.

## Preset

A saved state stored on a controller under an id from 1 to 250.
`sync_save()` saves one under the same id on every controller. See
[Presets and palettes](guides/presets-palettes.md).

## Run

One stretch of LEDs between recorded [boundaries](#boundary) on one
[bus](#bus), named `<controller>.pin<gpio>.<part>`, e.g.
`p0.pin16.post`. Runs depend only on boundaries, never on a layout.
See [Live view](guides/live-view.md#runs-the-pieces-a-view-is-drawn-from).

## Segment

WLED's unit of control: a range of pixels on one controller with its
own effect, colors, palette and brightness. Modeled by
[`Segment`][wled_conductor.models.Segment].

## Selector

The arguments that pick segments: `seg_kwd`, `seg_tags`/`tag_mode`,
`where_tags`, `exclude_kwd` and `seg_id`. See
[Selecting segments](concepts/selectors.md).

## Structural field

A segment field that shapes how pixels map, rather than what they show:
`rev`, `mi`, `grp`, `spc`, `of` and `bm`. Layouts always send them. See
[Layouts and boundaries](concepts/layouts.md#layouts-are-structure-never-appearance).

## Sync

Pushing every controller's queued changes, concurrently. See
[Queue, sync and history](concepts/sync.md).

## Tag

A label on a named segment, used by selectors. Tags exist only in
wled-conductor and are never sent to WLED. See
[Selecting segments](concepts/selectors.md#tags).

## Tag query

A boolean expression over tags, passed as `where_tags`:
`"(post | beam) & !street"`. See
[Selecting segments](concepts/selectors.md#tag-queries).

## Verdict

What a field difference means in a diff, from `IGNORE` to `BLOCK`. See
[Drift](concepts/drift.md#verdicts).

## View

A drawing of the installation, kept in its config: one stroke per
[run](#run), on which a live capture places each LED's current color.
See [Live view](guides/live-view.md).
