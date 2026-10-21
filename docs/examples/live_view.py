"""Live view examples (docs/guides/live-view.md).

tests/test_docs_examples.py runs these after the tutorial's setup: the
pergola with its post/beam boundaries marked and the `boundary` layout
applied.
"""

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
