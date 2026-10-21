# Live view

See what every controller is showing, laid out the way the LEDs sit,
with each segment's name beside it. A view is a drawing of the
installation, saved in its config; a capture reads the LEDs' current
colors into it, and plots them with matplotlib
(`pip install "wled-conductor[plot]"`).

## Runs: the pieces a view is drawn from

A view is drawn from *runs*: the stretches of LEDs between the
boundaries you recorded, one bus at a time. Each is named
`<controller>.pin<gpio>.<part>`:

```python
--8<-- "docs/examples/live_view.py:runs"
```

Runs come from the boundary records alone, so they stay the same
whichever layout is applied. That's why a view never needs redrawing
when you switch layouts. A bus with no boundaries marked is one
`unnamed` run. See [Layouts and boundaries](../concepts/layouts.md#from-boundaries-to-regions)
for how the boundaries become runs.

## Generate a view of parallel strings

When the strings run side by side (a tree's, a fence's), a view of
columns is the true picture, and needs no drawing. Each bus becomes a
column with its data-in end at the bottom, split into its runs:

```python
--8<-- "docs/examples/live_view.py:columns"
```

`save_cfg()` keeps the view in the installation's config file, under
`"views"`.

## Capture and plot

```python
--8<-- "docs/examples/live_view.py:capture"
```

Each LED is a dot in the color it shows right now. A tick across a
stroke marks where a segment starts or ends, and the segment's name
sits beside it. The title names each controller's layout, or says
there's no known layout when the live segments aren't the one last
applied.

The colors come from WLED's live feed, the one the WLED app's Peek
shows. Above a size limit that depends on the firmware build, a
controller sends only every 2nd or 3rd LED; the title says which. The
LEDs in between are drawn smaller, in colors blended from their
neighbors, so one lit LED between two dark ones doesn't show.

!!! warning "One live feed per controller"
    WLED sends its live feed to one client at a time. With Peek open in
    the WLED app, a capture can wait out its `timeout` and raise
    `LiveFeedTimeout`; close the app's Peek and try again.

## Draw any other shape

For anything that isn't parallel strings, give each run a stroke: a
straight line from where its first LED sits to where its last one sits,
in any units you like. The run's LEDs are spaced evenly along it, so
corners, diagonals and gaps need nothing special. Here the pergola,
seen from the street, as a row of posts with beams between them:

```python
--8<-- "docs/examples/live_view.py:draw"
```

Runs a view leaves out simply aren't drawn. A stroke naming a run the
boundaries don't produce (after re-marking, say) makes
`capture_view()` raise, naming the runs that do exist.

In the config file, the view reads:

```json
"views": {
  "street": {
    "strokes": [
      {"run": "p0.pin16.post", "start": [0, 0], "end": [0, 40]},
      {"run": "p0.pin16.beam", "start": [0, 40], "end": [60, 40]}
    ]
  }
}
```

## Related

- API: [`runs()`][wled_conductor.installation.Installation.runs],
  [`generate_view()`][wled_conductor.installation.Installation.generate_view],
  [`capture_view()`][wled_conductor.installation.Installation.capture_view],
  [`ViewCapture.plot()`][wled_conductor.live_view.ViewCapture.plot],
  [`View`][wled_conductor.live_view.View]
