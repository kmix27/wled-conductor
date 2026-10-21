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

## Stream it

To watch effects run, stream the view instead of capturing one frame:

```python
--8<-- "docs/examples/live_view.py:stream"
```

In a notebook, put the stream on its own as a cell's last line, and the
figure keeps updating. Run `%matplotlib widget` in a cell of its own
first, so the dots are recolored in place up to `fps` times a second.
Without it, the figure is redisplayed twice a second. Segment names
follow layout switches and edits made in the WLED app, since WLED
pushes every state change on the same connection. "Stop" (or
`await stream.stop()`) closes it.

The status line under the figure shows each controller's frames per
second. If another client takes a controller's feed (the WLED app's
Peek, say), WLED doesn't give it back, even after that client closes.
The status line says so, and "Reclaim feed" (or `await
stream.reclaim()`) takes it back.

## Draw and bind any other shape

For anything that isn't parallel strings, draw the installation as
straight lines, one per run, in any drawing tool, and export SVG.
Corners, diagonals, gaps and lengths are up to you: each run's LEDs are
spaced evenly along its line. Draw them roughly, as seen from where you
look at the installation; direction doesn't matter.

```python
--8<-- "docs/examples/live_view.py:svg"
```

Then bind the lines to runs in a notebook, with the installation lit:

```python
--8<-- "docs/examples/live_view.py:bind"
```

The widget walks every string from its data-in end. For each run, a
light chases along it on the hardware; click its line, near the end
the chase starts from, and the next run lights up. Without the `ipympl`
backend, pick the line's number instead (each line's number sits at its
first point, ●). "Skip run" leaves a run out, "Undo" steps back, and
"Save view" writes the view to the config file. The chase doesn't touch
segments or the running look: the lights go back to it when binding is
done, on "Stop lights", or within 2 seconds if the notebook stops.

If one run lights up two lines, a boundary between them isn't marked
yet: mark it (with [`boundary_slider()`](../getting-started.md#3-find-the-boundaries),
for example) and bind again.

!!! note "Receive UDP realtime"
    The chase uses WLED's UDP realtime protocol, which needs "Receive
    UDP realtime" on in WLED's sync settings. It is on by default.

### Strokes in code or in the file

A view is a list of strokes, each one run's line from its first LED to
its last, so you can also build one in code. Here the pergola, seen
from the street, as a row of posts with beams between them:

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
  [`bind_view()`][wled_conductor.installation.Installation.bind_view],
  [`capture_view()`][wled_conductor.installation.Installation.capture_view],
  [`stream_view()`][wled_conductor.installation.Installation.stream_view],
  [`ViewCapture.plot()`][wled_conductor.live_view.ViewCapture.plot],
  [`View`][wled_conductor.live_view.View],
  [`Drawing`][wled_conductor.live_view.Drawing],
  [`Device.send_realtime()`][wled_conductor.device.Device.send_realtime]
