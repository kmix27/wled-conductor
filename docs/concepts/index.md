# How it works

wled-conductor is a thin layer over WLED's JSON API. It doesn't run
effects or stream pixels. It keeps a model of every controller's state,
gives the parts of your installation names, and sends each controller
exactly the changes you ask for. This page shows how the pieces fit
together; the pages after it go deeper on each one.

## The pieces

```mermaid
flowchart TB
    cfg[("Installation config<br/>~/.wled_conductor/installations/&lt;name&gt;.json")]
    inst["<b>Installation</b><br/>one namespace for every controller"]
    d0["<b>Device</b> p0<br/>state, effects, palettes, presets"]
    d1["<b>Device</b> p1"]
    w0(["WLED controller<br/>192.0.2.10"])
    w1(["WLED controller<br/>192.0.2.11"])
    stores[("Local stores<br/>boundaries · applied layouts<br/>synced presets/palettes")]
    cfg -- "load()" --> inst
    inst --> d0 & d1
    d0 -- "JSON API" --> w0
    d1 -- "JSON API" --> w1
    inst <--> stores
```

[`Installation`][wled_conductor.installation.Installation]
:   Owns every controller and merges their named segments into one
    namespace. Almost everything you do goes through it:
    `inst.seg(where_tags="beam", ...)` reaches beams on every controller
    at once.

[`Device`][wled_conductor.device.Device]
:   One controller: its typed [`State`][wled_conductor.models.State]
    (with one [`Segment`][wled_conductor.models.Segment] per WLED
    segment), its effect and palette lists, presets, and physical
    [buses](../glossary.md#bus). Each one is also an attribute of the
    installation (`inst.p0`), for controller-specific work.

[`InstallationConfig`][wled_conductor.config.InstallationConfig]
:   What you've authored: controllers, IPs and [layouts](layouts.md).
    It lives in a hand-editable JSON file and is the source of truth for
    anything you named or tagged. See [Your data on disk](data.md).

Local stores
:   What wled-conductor has learned or done: recorded boundaries, which
    layout was last applied to each controller, which presets and
    palettes were synced. They're keyed by hardware identity (MAC
    address), so they follow a controller even if its IP changes.

## One namespace

When a layout is applied, every named segment on every controller goes
into one index, `inst.seg_idx`, which maps each name to the controller
and segment id it lives at:

```python
--8<-- "docs/examples/concepts.py:seg_idx"
```

[Selectors](selectors.md) such as `seg_kwd="beam"`, `seg_tags=["street"]`
and `where_tags="post & even"` are matched against this index, so one
call can touch segments on any number of controllers. You never need to
know which controller a name lives on, or its segment id there.

## Queue, then push

Methods like `seg()`, `pal()`, `state()` and `set_layout()` don't talk
to the network. They update the local model and return the
installation, so they chain. `sync()` then sends each controller the
fields that changed, all controllers concurrently:

```mermaid
sequenceDiagram
    participant You
    participant Installation
    participant p0 as WLED p0
    participant p1 as WLED p1
    You->>Installation: seg(where_tags="beam", fx=2)
    You->>Installation: offsets("global_stagger", where_tags="beam")
    You->>Installation: sync()
    par one request each, at once
        Installation->>p0: changed fields for p0's beams
        Installation->>p1: changed fields for p1's beams
    end
    p0-->>Installation: new state
    p1-->>Installation: new state
```

Pushing every controller at once keeps animations in step better than
WLED's own UDP sync, which adds a hop of latency between nodes. Details,
undo history and failure handling are in
[Queue, sync and history](sync.md).

## The path through these pages

1. **[Layouts and boundaries](layouts.md):** how physical parts become
   named segments, and why layouts carry structure but never appearance.
2. **[Selecting segments](selectors.md):** names, substrings, tags and
   tag queries, and how they combine.
3. **[Queue, sync and history](sync.md):** what's sent when, rollback,
   undo.
4. **[Drift](drift.md):** comparing live hardware with what you applied.
5. **[Palettes and presets](palettes-presets.md):** sharing looks across
   controllers whose firmware numbers things differently.
6. **[Your data on disk](data.md):** every file wled-conductor keeps, and
   which one is in charge.
7. **[Firmware and hardware](firmware.md):** versions, ESP8266 limits,
   and what to configure in WLED itself.
