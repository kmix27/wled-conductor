"""Live view examples (docs/guides/live-view.md).

tests/test_docs_examples.py runs these after the tutorial's setup: the
pergola with its post/beam boundaries marked and the `boundary` layout
applied.
"""

import asyncio

from wled_conductor import Installation


async def runs(inst: Installation):
    # --8<-- [start:runs]
    runs = await inst.runs()
    print(len(runs))  # 16
    for run in runs[:2]:
        print(run.id, run.start, run.stop)
    # p0.pin16.post 0 40
    # p0.pin16.beam 40 100
    # --8<-- [end:runs]


async def columns(inst: Installation):
    # --8<-- [start:columns]
    view = await inst.generate_view()  # stored as cfg.views["columns"]
    inst.save_cfg()
    print(view.strokes[0])
    # Stroke(run='p0.pin16.post', start=(0.0, 0.0), end=(0.0, 40.0))
    # --8<-- [end:columns]


async def capture(inst: Installation):
    # --8<-- [start:capture]
    cap = await inst.capture_view("columns")
    print(cap.frames["p0"].stride)  # 1 -- every LED sent
    cap.plot()
    # --8<-- [end:capture]


async def stream(inst: Installation):
    # --8<-- [start:stream]
    stream = await inst.stream_view("columns")
    stream  # in a notebook: the live figure, with Stop and Reclaim feed
    # --8<-- [end:stream]
    print(stream.capture().layouts)  # {'p0': 'boundary', 'p1': 'boundary'}
    await stream.stop()


async def record(inst: Installation):
    # --8<-- [start:record]
    await inst.seg(fx=inst.fx.Rainbow(speed=40), pal=inst.palettes.Lava).sync()
    stream = await inst.stream_view("columns")
    rec = await stream.record(10, label="rainbow lava")  # every frame, for 10 seconds
    # prints: recording started: .../recordings/pergola/...
    # prints: recording written: .../recordings/pergola/... (... s, frames p0: ..., p1: ...)
    print(rec.frames("p0").shape[1:])  # (400, 3) -- per frame: 400 pixels, RGB
    look = rec.meta["states"][0]["look"][0]  # p0's first segment, at the start
    print(look["fx"], look["pal"]["name"])
    # {'key': 'Rainbow', 'name': 'Rainbow', 'params': {'speed': 40, 'size': 128}} Lava
    # --8<-- [end:record]
    await stream.stop()
    # --8<-- [start:recordings]
    print(len(inst.recordings()))  # 1
    await inst.replay(rec.push).sync()  # the look it recorded, back on
    # --8<-- [end:recordings]


async def record_open(inst: Installation):
    stream = await inst.stream_view("columns")
    # --8<-- [start:record_open]
    recorder = await stream.start_recording(label="storm", folder="storms")
    # prints: recording started: .../recordings/pergola/storms/...
    await asyncio.sleep(60)  # or wait for anything else
    print(recorder.frames, recorder.size)  # {'p0': ..., 'p1': ...} ... -- so far
    rec = await recorder.stop()  # whenever you like: writes it
    # prints: recording written: .../recordings/pergola/storms/... (... s, frames p0: ..., p1: ...)
    print(rec.path.parent.name)  # storms
    # --8<-- [end:record_open]
    await stream.stop()


async def serve(inst: Installation):  # opens a browser: compiled, not run
    # --8<-- [start:serve]
    server = await inst.serve_view()  # the first view in the config
    print(server.url)  # http://127.0.0.1:53817/view/pergola -- a free port
    # ... watch, in any number of tabs; then
    await server.stop()
    # --8<-- [end:serve]


async def serve_root(inst: Installation):  # opens a browser: compiled, not run
    # --8<-- [start:serve_root]
    # The page records under ~/.wled_conductor/recordings/pergola/sweeps/
    # and its subfolders, and nowhere else.
    server = await inst.serve_view(recordings_root="sweeps")
    # ... record from the page into, say, "rain"; then
    print(inst.recordings(folder="sweeps/rain"))
    # --8<-- [end:serve_root]
    await server.stop()


async def serve_lan(inst: Installation):  # opens a browser: compiled, not run
    # --8<-- [start:serve_lan]
    server = await inst.serve_view(host="0.0.0.0", port=8765)
    print(server.urls)
    # ['http://127.0.0.1:8765/view/pergola', 'http://192.0.2.20:8765/view/pergola']
    # --8<-- [end:serve_lan]
    await server.stop()


async def svg(inst: Installation):
    # --8<-- [start:svg]
    from wled_conductor import Drawing

    # A post and its beam drawn as one polyline: two lines.
    drawing = Drawing.from_svg(
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<polyline points="0,100 0,60 60,60"/></svg>'
    )  # or Drawing.from_svg("pergola.svg")
    print(drawing.lines)
    # [((0.0, -100.0), (0.0, -60.0)), ((0.0, -60.0), (60.0, -60.0))]
    # --8<-- [end:svg]


async def bind(inst: Installation):  # opens a browser: compiled, not run
    # --8<-- [start:bind]
    from wled_conductor import Drawing

    binder = await inst.bind_view("street", Drawing.from_svg("pergola.svg"))
    binder  # in a notebook: a link to the page
    # --8<-- [end:bind]


async def edit(inst: Installation):  # opens a browser: compiled, not run
    # --8<-- [start:edit]
    await inst.edit_view("street")  # every tab of the page edits it
    await inst.edit_view("garden", new=True)  # or draw a view from nothing
    # --8<-- [end:edit]


async def draw(inst: Installation):
    # --8<-- [start:draw]
    from wled_conductor import Stroke, View

    # Seen from the street: eight posts in a row, 60 apart, each
    # string's beam running from the top of its post to the next.
    strokes = []
    for c, ctrl in enumerate(("p0", "p1")):
        for i, pin in enumerate((16, 17, 18, 19)):
            x = 60 * (4 * c + i)
            strokes.append(Stroke(f"{ctrl}.pin{pin}.post", (x, 0), (x, 40)))
            strokes.append(Stroke(f"{ctrl}.pin{pin}.beam", (x, 40), (x + 60, 40)))
    inst.cfg.views["street"] = View(strokes)
    inst.save_cfg()

    cap = await inst.capture_view("street")
    print(len(cap.leds()["index"]))  # 800
    cap.plot()
    # --8<-- [end:draw]
