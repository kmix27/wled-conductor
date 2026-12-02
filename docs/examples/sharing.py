"""Presets and palettes guide examples (docs/guides/presets-palettes.md).

tests/test_docs_examples.py runs these after the tutorial's setup (which
already saved "dusk" as preset 3). Before `propagate`, it gives p0 a
second custom palette at id 199, as if made in WLED's own palette editor;
before `backfill`, a third controller, p2, is on the network, and
`check_palettes` and `fix_palettes` run on the installation `backfill`
loads.
"""

from wled_conductor import Installation


async def save(inst: Installation):
    # --8<-- [start:save]
    await inst.seg(where_tags="beam", fx=9).sync_save("rainbow beams")
    # prints: Saved 'boundary:rainbow beams' to preset id 4 on 2 controller(s): ['p0', 'p1']

    # A block of ids for one show, filled from the bottom:
    await inst.sync_save("act 1", id=(20, 30), prepend_layout=False)
    # prints: Saved 'act 1' to preset id 20 on 2 controller(s): ['p0', 'p1']
    # --8<-- [end:save]


async def recall(inst: Installation):
    # --8<-- [start:recall]
    await inst.state(ps=20).sync()  # load preset 20 on every controller

    # The preset also restores the layout it was saved on:
    await inst.set_layout("string").sync()  # whole strings
    print(inst.curr_layout)  # string
    await inst.state(ps=20).sync()
    print(inst.curr_layout)  # boundary
    await inst.seg(where_tags="beam", fx=9).sync()  # boundary's names work again
    # --8<-- [end:recall]


async def playlist(inst: Installation):
    # --8<-- [start:playlist]
    # Alternate the two looks saved above, a minute each, with a 2 s crossfade:
    await inst.sync_save_playlist("beams and act 1", [4, 20], dur=60 * 10,
                                  transition=2 * 10, id=30)
    # prints: Saved playlist 'beams and act 1' (presets [4, 20]) to preset id 30 on 2 controller(s): ['p0', 'p1']

    # Saving started it. Later, start it on every controller at once:
    await inst.state(ps=30).sync()
    # --8<-- [end:playlist]


async def backfill(inst: Installation):
    # --8<-- [start:backfill]
    from wled_conductor import ControllerConfig

    inst.cfg.controllers["p2"] = ControllerConfig(ip="192.0.2.12")
    inst.save_cfg()
    inst = await Installation.load("pergola")

    print(inst.sync_coverage())
    # {3: ['p2'], 4: ['p2'], 20: ['p2'], 30: ['p2']}

    # Recreate "act 1" on p2, then save it into the same id there.
    await inst.state(on=True).sync_save("act 1", id=20, overwrite=True,
                                        prepend_layout=False, ctrl_names=["p2"])
    # prints: Saved 'act 1' to preset id 20 on 1 controller(s): ['p2']
    print(inst.sync_coverage())  # {3: ['p2'], 4: ['p2'], 30: ['p2']}
    # --8<-- [end:backfill]
    return inst


async def check_palettes(inst: Installation):
    # --8<-- [start:check_palettes]
    inst.palettes.show(kind="custom")  # in a notebook: the table above

    for row in inst.palettes.report(kind="custom"):
        print(row.keys, row.status, sorted(row.missing))
    # {'p0': 'DuskSky', 'p1': 'DuskSky'} partial ['p2']
    # {'p0': 'Ember', 'p1': 'Ember'} partial ['p2']
    # --8<-- [end:check_palettes]


async def fix_palettes(inst: Installation):
    # --8<-- [start:fix_palettes]
    try:
        inst.pal(inst.palettes.DuskSky)
    except ValueError as e:
        print(e)
    # DuskSky isn't on p2. To fix, copy p0's DuskSky:
    #     await inst.propagate_palette("p0", 200, targets=["p2"])

    await inst.propagate_palette("p0", 200, targets=["p2"])
    # prints: Pushed DuskSky to custom palette slot 0 (id 200) on 1 controller(s): ['p2']
    await inst.pal(inst.palettes.DuskSky).sync()  # every controller now
    # --8<-- [end:fix_palettes]


async def push(inst: Installation):
    # --8<-- [start:push]
    from wled_conductor import Colors
    from wled_conductor.palette_sync import build_custom_palette_stops

    stops = build_custom_palette_stops([
        (0, Colors.MidnightBlue),
        (128, Colors.Amber),
        (255, Colors.Ivory),
    ])
    await inst.push_palette(stops, "dusk sky")
    # prints: Pushed DuskSky to custom palette slot 0 (id 200) on 2 controller(s): ['p0', 'p1']

    await inst.pal(inst.palettes.DuskSky, where_tags="beam").sync()
    print(inst.palettes["dusk sky"])  # <Palette DuskSky (custom)>
    # --8<-- [end:push]


async def propagate(inst: Installation):
    # --8<-- [start:propagate]
    # A palette just made in WLED's editor on p0 landed at id 199 there.
    await inst.propagate_palette("p0", 199, name="ember")
    # prints: Pushed Ember to custom palette slot 1 (id 199) on 1 controller(s): ['p1']
    print(inst.p1.palettes.id_of(inst.palettes.Ember))  # 199
    # --8<-- [end:propagate]


async def builder(inst: Installation):
    # --8<-- [start:builder]
    from wled_conductor import Colors

    display(inst.palette_builder(  # noqa: F821 -- a notebook cell
        [(0, Colors.MidnightBlue), (128, Colors.Amber), (255, Colors.Ivory)],
        name="dusk sky",
    ))
    # --8<-- [end:builder]
