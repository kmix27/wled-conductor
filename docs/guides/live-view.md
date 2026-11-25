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

To watch effects run in a notebook, stream the view instead of
capturing one frame (or [view it in a browser](#view-it-in-a-browser),
which fits the window and zooms):

```python
--8<-- "docs/examples/live_view.py:stream"
```

In a notebook, put the stream on its own as a cell's last line, and the
figure keeps updating. It takes the view's shape, as a captured frame's
plot does, at most 10 inches wide. Run `%matplotlib widget` in a cell of its own
first, so the dots are recolored in place up to `fps` times a second.
Without it, the figure is redisplayed twice a second. Segment names
follow layout switches and edits made in the WLED app, since WLED
pushes every state change on the same connection. "Stop" (or
`await stream.stop()`) closes it.

A second stream of the same installation (or a recording, or a
capture) shares the first one's connection to each controller, since
WLED feeds one client at a time; stopping one stream leaves the
connection to the others. The status line under the figure shows each
controller's frames per second. If another client takes a
controller's feed (the WLED app's Peek, say), WLED doesn't give it
back, even after that client closes.
The status line says so, and "Reclaim feed" (or `await
stream.reclaim()`) takes it back.

## Record it

To keep what a stream shows, record it: every frame each controller
sends, for as long as you ask, saved with the look that produced it.
The stream keeps drawing while it records.

```python
--8<-- "docs/examples/live_view.py:record"
```

A recording is a directory under
`~/.wled_conductor/recordings/<installation>/`, named by when it
started. `folder=` puts it somewhere else: a relative folder is under
that one (`folder="rain"` writes to
`.../recordings/<installation>/rain/`), an absolute one is used as is.
`frames.npz` holds each controller's frames as numpy arrays, with when
each arrived and where each pixel sits on the view.
`recording.json` holds everything needed to read and replay them:

- the look as authored: each segment's effect and palette by name,
  with the effect's parameters, the palette's gradient and the colors,
  and the command that produced it when the
  [push log](../concepts/sync.md#the-push-log) has one that still
  matches;
- the look as it renders: each segment's canonical look, which keeps
  only what changes the LEDs (the parameters the effect uses, the color
  slots it or its palette draws from, by the same rules as
  [drift](../concepts/drift.md#verdicts)), and a hash of it, so two
  recordings of the same look share a `look_hash` whatever the
  brightness, and `repeat` counts the earlier ones in the same folder;
- each effect's controls: slot, label, range and default;
- every state change and every push made while recording, each with
  its time;
- the layout, the view and its runs, and each controller's firmware
  version, LED count, stride, and color gamma and current-limiter
  settings.

The frames are the live feed: what WLED computed, before color gamma
and the current limiter. Global brightness doesn't change them (at 0
the feed goes dark); segment brightness does. With a stride, only the
LEDs the controller sent are stored. A state change is stamped when
WLED pushes it, up to a second after the frames show it.

`fps=` keeps fewer frames (about 20 a second arrive). From a script,
[`record_view()`][wled_conductor.installation.Installation.record_view]
opens a stream, records and closes it. List recordings (one folder's
at a time: `inst.recordings(folder="rain")`), and bring a recorded look
back:

```python
--8<-- "docs/examples/live_view.py:recordings"
```

[`Recording.load()`][wled_conductor.recording.Recording.load] opens one
from its directory.

To record for as long as something takes rather than a fixed time,
start a recording and stop it later:

```python
--8<-- "docs/examples/live_view.py:record_open"
```

While it runs, the recorder reports `elapsed`, `frames` (per
controller) and `size` (the frames kept so far, before compression;
the written file is usually several times smaller), and the stream's
status line says it's recording. Frames go to disk as they arrive, so
a long recording doesn't fill memory. The recording's directory gets
its `recording.json` only when it's written, so a directory without
one is a recording still running (or cut off by a crash), and
`recordings()` leaves it out. Stopping the stream writes a recording
that's still open.

## View it in a browser

A notebook figure is a fixed-size picture. To watch a view the way you
watch the installation, serve it as a web page:

```python
--8<-- "docs/examples/live_view.py:serve"
```

`serve_view()` starts a small web server inside the kernel, opens the
page in your browser and returns; the kernel stays free. The page
updates with every frame the controllers send (about 20 a second) and
follows layout switches and edits in the WLED app. Open it in as many
tabs as you like: the server holds one connection per controller and
sends every tab every frame. A `stream_view()`, `record_view()` or
`capture_view()` in the same kernel shares those connections too, so
none of them takes the live feed from another.

The view fills the window, shaped as the notebook plot is. Scroll to
zoom (at the pointer), drag to pan, and double-click to fit it again.
There are no labels by default: hover over an LED to see its
controller, index, run, segment, effect, palette and color, and
whether the controller sent that LED or it's drawn in a color blended
from its neighbors (drawn smaller, as in the notebook). "Segment
edges" and "segment names" turn on the ticks and names, and the page
remembers them.

The header shows each controller's layout, how many of its LEDs the
feed sends, and its frames per second. When a controller's live
segments no longer match the layout last applied (an edit in the WLED
app, say), it says so. If another client takes a controller's feed,
the header says that too, and "Reclaim feed" takes it back.

Calling `serve_view()` again (re-running the cell) stops the previous
server first: its tabs say so and link to the new page.

### Record from the page

"Record" starts a recording of everything the page shows, with the
label and folder typed beside it, and "Stop" writes it; meanwhile the
page shows how long it has run, the frames kept and their size so far,
and then the written recording's path and size, with any problem (a
controller that sent no frames, say). It's the same recording
[`start_recording()`](#record-it) makes, listed by
`inst.recordings(folder=...)`.

Because the page makes the server write files, it can only write under
one folder, `recordings_root`, which only Python sets. The page's
folder is relative to it (empty for the root itself); an absolute
path, a `..` or a symlink leading out is refused. By default the root
is the installation's own recordings folder:

```python
--8<-- "docs/examples/live_view.py:serve_root"
```

One recording runs at a time per server, whichever tab started it, and
every tab shows its progress. Stopping the server writes a recording
that's still running.

### Beyond this machine

By default the server only accepts this machine. To watch from a phone
or another computer on the LAN, listen on every interface:

```python
--8<-- "docs/examples/live_view.py:serve_lan"
```

The LAN address is logged with the local one (`show_log()` prints
both) and kept in `server.urls`. Anyone on the network who can reach
the port can then watch, reclaim feeds, record, bind and edit views:
binding lights the hardware and "Save view" writes the installation's
config file. So do this on a network you trust; recordings still go only
under `recordings_root`. To bind from a phone, start the server this
way before calling `bind_view()`, which then binds in it.
The server refuses pages from other sites (a request's `Origin` must be
its own page) and names that aren't this machine, so a web page
elsewhere can't use it through your browser.

!!! note "WLED's app and the page"
    The page, `stream_view()` and recordings in one kernel share each
    controller's feed, but WLED's own app is another client: opening
    its Peek takes the feed away from all of them, and the header says
    so. Close Peek and press "Reclaim feed".

## Draw and bind any other shape

For anything that isn't parallel strings, draw the installation as
straight lines, one per run, in any drawing tool, and export SVG.
Corners, diagonals, gaps and lengths are up to you: each run's LEDs are
spaced evenly along its line. Draw them roughly, as seen from where you
look at the installation; direction doesn't matter.

```python
--8<-- "docs/examples/live_view.py:svg"
```

Then bind the lines to runs, with the installation lit:

```python
--8<-- "docs/examples/live_view.py:bind"
```

Binding happens in the [browser page](#view-it-in-a-browser): a page
already open switches to binding, or `bind_view()` starts the server
and opens one. It walks every string from its data-in end. For each
run, a light chases along it on the hardware, from its first LED,
which stays green, to its last, taking 2.5 seconds whatever the run's
length, so a short run is easy to catch. The panel above the drawing
names the run and shows its LEDs as the hardware does, first LED on the
left. Click its line near the end the chase starts from (the green
one):
one click picks the line and the run's direction. The line flashes,
its LEDs appear on it in their live colors, and the next run lights
up. Lines still to bind are grey; bound ones are dimmed under their
LEDs. Zoom and pan as when watching; a press that moves is a pan, not
a click. "Skip run" leaves a run out, "Undo" steps back, and "Save
view" writes the view to the config file. "End binding" goes back to
watching: the view just saved, or what the page showed before
(anything unsaved is dropped). A page with no binding offers "New
view…": name the view and pick an SVG file to bind, or "Draw it here"
to [draw it in the page](#edit-a-view-in-the-page) instead.

Every tab shows the binding, and any of them can click, a phone in the
yard included (see [Beyond this machine](#beyond-this-machine)). A
click made just as another tab bound the run, or just after a short
run moved on, is refused rather than binding the next run ("the
binding changed"); look and click again.

The chase doesn't touch segments or the running look: the lights go
back to it when binding is done, on "Stop lights", or within 2 seconds
if the notebook stops. "Stop lights" then reads "Light run", which
lights the current run again. The chase also stops by itself after 5
minutes with no binding (`idle_stop=` changes that), and the page says
so.

Only one binder lights the hardware at a time. Running the
`bind_view()` cell again closes the previous binder first: its chase
stops, its controller goes back to the running look, and the page
binds the new one. So does starting a binding from the page. Calling
`serve_view()` again ends a binding in progress, and recording waits
until binding ends.

The notebook widget is still there: `bind_view(..., widget=True)`
shows the drawing as a matplotlib figure to click (with the `ipympl`
backend, `%matplotlib widget`) or bind by line number (each line's
number sits at its first point, ●).

If one run lights up two lines, a boundary between them isn't marked
yet. Press "Lights two lines?": the run lights orange up to a cut and
blue after it, with the two LEDs at the cut white. Move the slider
until the cut sits where one line meets the other, name the two
pieces, and "Split here". Binding goes on with the first piece; the
other is next. Giving the first piece the run's own name keeps its id,
so another view that binds the run keeps it, shorter. The split is
held in the page until "Save view", which writes the new boundaries to
the boundary store along with the view, and says which other views
bind the run that was split; until then "Undo" takes it back, and
"End binding" drops it. Layouts made from boundaries
(`generate_layouts()`) don't have the split until you regenerate them.
To mark boundaries without binding, use
[`boundary_slider()`](../getting-started.md#3-find-the-boundaries).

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

## Edit a view in the page

A view rarely comes out right the first time: a line drawn a little
long, a corner that doesn't meet, a run left out. Fix it in the page
instead of going back to the drawing tool:

```python
--8<-- "docs/examples/live_view.py:edit"
```

Or press "Edit view" on a page that shows the view. Every tab switches
to editing. The view's lines are drawn over a grid, with the LEDs on
them in their live colors and a dot at each end: green where the run's
first LED is, light grey at its last.

- **Move an end:** drag its dot. It snaps to another line's end when
  it comes near one, so corners meet exactly; hold Alt to place it
  freely, or Shift to keep the line straight (level, upright or at
  45°). "Snap to grid" puts dragged ends on the grid instead.
- **Move a line:** drag it by its middle; its LEDs move with it.
- **Select a line:** click it. The panel names its run and its ends'
  coordinates, which you can type; "Reverse" swaps its ends (the run
  starts from the other one), and "Delete" (or the Delete key) removes
  it, leaving its run out of the view.
- **Draw a line:** choose the draw tool (or press D), pick the run it
  binds under "new line's run", and drag from where the run's first
  LED is to its last. The next run not in the view is picked for you,
  so drawing the runs in order is one drag each. A line can also have
  no run (dashed): bind it later.
- **Undo and redo** step through every change (Ctrl/⌘+Z, and
  Ctrl/⌘+Shift+Z).

"Save view" writes the view to the config file; "Close" goes back to
watching it (anything unsaved is dropped). Any tab can edit; an edit
made just as another tab changed the view is refused ("the view
changed"), and the page shows the view as it is now.

To draw a view from nothing, press "New view…", name it and press
"Draw it here", or call `edit_view(name, new=True)`. Draw the lines
with no run when you don't know which run is which, then press "Bind
unbound lines…": it binds them [with the lights on](#draw-and-bind-any-other-shape),
lighting each run not in the view in turn while you click its line.
The lines you already bound stay as they are, and when binding ends
(saved or not), editing goes on with the runs it bound.

A stroke whose run the boundaries no longer produce (after re-marking,
say) becomes a line with no run, so its place in the drawing isn't
lost. Editing and recording exclude each other, as binding and
recording do.

## Related

- API: [`runs()`][wled_conductor.installation.Installation.runs],
  [`generate_view()`][wled_conductor.installation.Installation.generate_view],
  [`bind_view()`][wled_conductor.installation.Installation.bind_view],
  [`edit_view()`][wled_conductor.installation.Installation.edit_view],
  [`ViewEdit`][wled_conductor.live_view.ViewEdit],
  [`ViewBinder`][wled_conductor.view_binder.ViewBinder],
  [`capture_view()`][wled_conductor.installation.Installation.capture_view],
  [`stream_view()`][wled_conductor.installation.Installation.stream_view],
  [`serve_view()`][wled_conductor.installation.Installation.serve_view],
  [`ViewServer`][wled_conductor.view_server.ViewServer],
  [`record_view()`][wled_conductor.installation.Installation.record_view],
  [`start_recording()`][wled_conductor.live_stream.ViewStream.start_recording],
  [`Recording`][wled_conductor.recording.Recording],
  [`ViewCapture.plot()`][wled_conductor.live_view.ViewCapture.plot],
  [`View`][wled_conductor.live_view.View],
  [`Drawing`][wled_conductor.live_view.Drawing],
  [`Device.send_realtime()`][wled_conductor.device.Device.send_realtime]
