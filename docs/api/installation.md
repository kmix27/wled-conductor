# Installation

The entry point for almost everything: every controller in one namespace. Start with [Getting started](../getting-started.md) for a walk-through, or [How it works](../concepts/index.md) for the big picture.

::: wled_conductor.installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      members: false

::: wled_conductor.installation.Installation
    options:
      heading_level: 2
      members: false
      summary: false

## Connect and configure

Build an installation from a config, and write the config back. See [Getting started](../getting-started.md#2-connect) and [Your data on disk](../concepts/data.md).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - create
        - load
        - save_cfg
        - print_cfg

## Find boundaries

Locate physical landmarks on the hardware and record them, once. See [Getting started](../getting-started.md#3-find-the-boundaries).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - ruler_sweep
        - bisect_boundary
        - boundary_slider
        - mark_boundary
        - mark_uniform_boundary
        - mark_bus_bounds
        - get_boundaries
        - get_boundaries_all

## Layouts

Build layouts from boundaries, apply them, and check they're still in place. See [Layouts and boundaries](../concepts/layouts.md) and [Drift](../concepts/drift.md).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - generate_layouts
        - layout_plan
        - rebuild_stem_tags
        - set_layout
        - layout_drift

## Live view

See what every controller shows, placed on a drawing of the installation. See [Live view](../guides/live-view.md).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - runs
        - generate_view
        - bind_view
        - edit_view
        - capture_view
        - stream_view
        - serve_view
        - record_view
        - recordings

## Build a look

Queue changes on the segments a selector picks, across every controller, or preview what it picks with [`select()`](#wled_conductor.installation.Installation.select). Nothing is sent until [`sync()`](#wled_conductor.installation.Installation.sync). See [Building looks](../guides/looks.md) and [Selecting segments](../concepts/selectors.md).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - seg
        - select
        - fx
        - eff
        - pal
        - palettes
        - speed
        - primary
        - secondary
        - tertiary
        - offsets
        - state
        - bri
        - "on"
        - "off"

## Tags

Label named segments for selection. See [Selecting segments](../concepts/selectors.md#tags).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - tag
        - untag
        - add_tag_where
        - tags_for
        - names_with_tag

## Push and undo

Send queued changes, step back through history, bring back any earlier look, and re-read the hardware. See [Queue, sync and history](../concepts/sync.md).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - sync
        - on_sync
        - off_sync
        - demo_sync
        - revert
        - push_log
        - replay
        - status_update

## Presets

Save looks, and playlists of them, under one preset id on every controller. See [Presets and palettes](../guides/presets-palettes.md).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - sync_save
        - sync_save_playlist
        - sync_coverage
        - clear_synced_store

## Custom palettes

Share custom palettes across controllers, in one slot and under one name. See [Presets and palettes](../guides/presets-palettes.md#share-a-custom-palette).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - push_palette
        - propagate_palette
        - palette_builder

## Attributes

State the installation keeps. Most code only needs `failed`, `cfg` and the per-controller attributes (`inst.p0`).

::: wled_conductor.installation.Installation
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - ctrl
        - failed
        - cfg
        - layouts
        - seg_idx
        - seg_tags
        - tag_idx
        - curr_layout
        - boundaries
        - device_state
        - identity_by_ctrl
        - ctrl_by_identity_key
