# Device

One WLED controller. Most code reaches devices through an [`Installation`][wled_conductor.installation.Installation] (`inst.p0`); use a `Device` directly for [single-controller scripts](../guides/single-device.md) or controller-specific work.

::: wled_conductor.device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      members: false

::: wled_conductor.device.Device
    options:
      heading_level: 2
      members: false
      summary: false

## Connect

Create a device and read what it reports.

::: wled_conductor.device.Device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - create
        - status_update
        - fetch_live
        - fetch_buses
        - bus_for_index

## Queue changes

Setters queue changes on the local model and return the device, so they chain. `seg_id` takes a segment selector (see the class description). See [Addressing segments](../guides/addressing.md#one-controller-at-a-time).

::: wled_conductor.device.Device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - set_seg_kwargs
        - set_state_kwargs
        - fx
        - set_effect
        - palettes
        - set_pal
        - set_speed
        - set_primary_color
        - set_secondary_color
        - set_tertiary_color
        - set_all_black
        - bri
        - "on"
        - "off"
        - reverse
        - unreverse
        - illuminate_index

## Push, undo and restore

Send what's queued, or go back. See [Queue, sync and history](../concepts/sync.md).

::: wled_conductor.device.Device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - update
        - post_state
        - revert
        - snapshot
        - restore

## Layouts and drift

The device half of [`Installation.set_layout()`][wled_conductor.installation.Installation.set_layout] and of drift checks. See [Drift](../concepts/drift.md).

::: wled_conductor.device.Device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - stage_layout
        - changes_since
        - diff_context

## Live view

Read what the LEDs show, and point at LEDs without touching state. See [Live view](../guides/live-view.md).

::: wled_conductor.device.Device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - fetch_live_frame
        - send_realtime
        - release_realtime

## Custom palettes

Read and write custom palettes on this controller. See [Palettes and presets](../concepts/palettes-presets.md).

::: wled_conductor.device.Device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - fetch_custom_palette_data
        - write_custom_palette
        - custom_palette_base
        - custom_palette_max
        - setup_palette_index
        - update_palettes
        - build_distance_data

## Attributes

What the device knows about its controller.

::: wled_conductor.device.Device
    options:
      show_root_heading: false
      show_root_toc_entry: false
      heading_level: 3
      summary: false
      members:
        - ip
        - ctrl_name
        - state
        - info
        - effects
        - fxdata
        - palette_names
        - palette_data
        - buses
        - n_seg
        - maxseg
        - maxseg_override
        - named_seg_index
        - named_tags
        - active_layout
        - active_layout_source
        - applied_layout
        - device_identity
        - state_history
        - post_history
