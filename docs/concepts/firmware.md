# Firmware and hardware

wled-conductor talks to controllers through WLED's JSON API, so the
hardware side is set up in WLED itself. This page covers what to set up
there, and how differences between controllers are handled.

## What to set up in WLED

On each controller, in WLED's web UI:

- **Network.** Join your network and give the controller a fixed IP
  address; a DHCP reservation on your router is easiest. The
  installation config refers to controllers by IP.
- **LED outputs** (Config → LED Preferences). One output per physical
  string: GPIO pin, LED count, color order, LED type. wled-conductor
  reads these as [buses](../glossary.md#bus) and never changes them.
- **Power limits.** WLED's current limiter applies as usual.
  wled-conductor doesn't change it.

Leave segments, presets and sync groups alone; wled-conductor manages
those. 

!!! warning "UDP sync: Keep it off"
    WLED's own UDP sync isn't needed between controllers in one
    installation.  
    Since every controller gets its own push wled_conductor serves the same general goal. Using builtin UDP sync can and often will directly compete with wled_conductor. This can result in unintendid, difficult to debug consequences, so it's recommended you **do not use it** unless you know exactly what you're doing and why.


## Connecting

When an installation loads, each controller is read with three requests
in sequence over one connection (`/json`, `/json/fxdata` and
`/presets.json`), plus `/json/cfg` the first time its LED outputs are
needed. Requests to one controller never overlap, which keeps small
controllers responsive; different controllers are read in parallel.

A controller that times out or refuses the connection is retried
(`retries=2` by default). If it's still down, the installation loads
without it, warns, and lists it in `inst.failed`. Any other error is
raised, so a real bug isn't mistaken for a flaky device.

## Mixing firmware versions

Controllers on different WLED versions can share an installation. Each
one is handled according to its own version:

| Difference | How it's handled |
|---|---|
| New fields in WLED's responses | Fields this package doesn't model yet are dropped with a warning, not an error, so a firmware update doesn't break connecting. |
| Blend modes (`bm`), blending style (`bs`) | WLED 16.0+. Older controllers don't report them; drift checks show that as information rather than a difference. |
| Custom palette ids | Count down from 200 on 16.0+, from 255 before. [Palettes and presets](palettes-presets.md#custom-palettes) explains the consequences. |
| Effects | Ids, and some controls, change between versions. Effect values (`inst.fx.Rainbow()`) resolve on each controller; see [Effects across firmware](palettes-presets.md#effects-across-firmware). |

## ESP8266 controllers

ESP8266 boards work, with tighter limits:

- **Fewer segments.** The firmware reports its limit (`maxseg`), and
  layouts that don't fit aren't offered for that controller.
- **Ten custom palettes at most.**
  [`push_palette()`][wled_conductor.installation.Installation.push_palette]
  reports a full controller as failed and still writes to the others.
- **Truncated responses under memory pressure.** An ESP8266 low on
  memory can answer `/json` with keys missing. That's detected and
  treated like a connection failure, so it's retried.

## Things WLED does that are worth knowing

- **A preset load replies too early.** WLED's response to a preset load
  describes the state *before* the preset applies. wled-conductor
  re-reads the controller after such a push.
- **A single-pixel override stays lit.** Lighting one pixel through the
  API doesn't clear the previous one. The boundary tools black out each
  pixel explicitly.
- **Changing a segment's range clears its name** unless the name is
  sent too. Layouts always send names, so this only shows up after an
  edit made outside wled-conductor, as a cleared-name drift.
- **Deleting a segment that doesn't exist is harmless.** That's what
  lets a layout switch delete every id above the new layout's count
  without reading the device first.
- **The `wled` client library adds `"v": true`** to every command, so
  WLED replies with full state. If you see a `v` in a logged command,
  that's where it came from.

## Related

- [Getting started, step 1](../getting-started.md#1-before-you-start)
- [Palettes and presets](palettes-presets.md)
- [WLED documentation](https://kno.wled.ge/)
