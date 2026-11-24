"""Getting-started tutorial code, included into docs/getting-started.md.

Each function is one tutorial step. The `# --8<--` markers delimit the
snippet sections the page includes; tests/test_docs_examples.py runs the
steps in order against fake controllers, so every line shown is tested.
Interactive-only steps (a prompt or a notebook widget) are compiled but
not run.
"""

from wled_conductor import Installation


async def connect():
    # --8<-- [start:connect]
    from wled_conductor import Installation, InstallationConfig, show_log

    show_log()  # show what each call does, under the cell

    CFG = {
        "p0": {"ip": "192.0.2.10"},
        "p1": {"ip": "192.0.2.11"},
    }
    InstallationConfig.from_dict(CFG).save("pergola")  # contacts nothing

    inst = await Installation.load("pergola")
    print([d.ctrl_name for d in inst.ctrl])  # ['p0', 'p1']
    print(inst.failed)      # {} -- every controller answered
    # --8<-- [end:connect]
    return inst


async def look_at_buses(inst: Installation):
    # --8<-- [start:buses]
    for bus in await inst.p0.fetch_buses():
        print(bus.pin, bus.start, bus.len)
    # (16,) 0 100
    # (17,) 100 100
    # (18,) 200 100
    # (19,) 300 100
    # --8<-- [end:buses]


async def sweep(inst: Installation):
    # --8<-- [start:sweep]
    # Light every 10th pixel of segment 0 in turn, one second each.
    await inst.ruler_sweep("p0", seg_id=0, step=10, dwell=1.0)
    # --8<-- [end:sweep]


async def interactive_tools(inst: Installation):
    # --8<-- [start:bisect]
    # Lights a midpoint and asks: at or past the landmark? (y/n/q)
    idx = await inst.bisect_boundary("p0", seg_id=0, start=0, stop=100)
    # --8<-- [end:bisect]
    # --8<-- [start:slider]
    display(inst.boundary_slider("p0", seg_id=0))  # noqa: F821 -- notebook
    # --8<-- [end:slider]
    return idx


async def mark(inst: Installation):
    # --8<-- [start:mark]
    for ctrl in ("p0", "p1"):
        await inst.mark_bus_bounds(ctrl)  # each string's first/last pixel
        # Every string climbs a 40-pixel post, then runs along a beam.
        await inst.mark_uniform_boundary(ctrl, "post_end", 39)
        await inst.mark_uniform_boundary(ctrl, "beam_start", 40)

    print(inst.get_boundaries_all("p0")["pin:16"])
    # {'bus_start': {'local': 0, 'global': 0},
    #  'bus_end': {'local': 99, 'global': 99},
    #  'post_end': {'local': 39, 'global': 39},
    #  'beam_start': {'local': 40, 'global': 40}}
    # --8<-- [end:mark]


async def generate(inst: Installation):
    # --8<-- [start:generate]
    await inst.generate_layouts(overlay_bm=1)
    inst.save_cfg()

    print(sorted(inst.layouts["p0"]))
    # ['boundary', 'boundary_overlay', 'boundary_string_overlay',
    #  'string', 'string_overlay']
    print([name for name, *_ in inst.layouts["p0"]["boundary"]])
    # ['p0_s0_post', 'p0_s0_beam', 'p0_s1_post', 'p0_s1_beam',
    #  'p0_s2_post', 'p0_s2_beam', 'p0_s3_post', 'p0_s3_beam']
    # --8<-- [end:generate]


async def apply(inst: Installation):
    # --8<-- [start:apply]
    await inst.set_layout("boundary").sync()

    print(await inst.layout_drift())
    # p0: layout 'boundary' (active) -- matches
    #   note: compared against what was applied at ... (this session)
    # p1: layout 'boundary' (active) -- matches
    #   note: compared against what was applied at ... (this session)
    # --8<-- [end:apply]


async def tag(inst: Installation):
    # --8<-- [start:tags]
    print(sorted(inst.tags_for("p1_s2_beam")))
    # ['beam', 'even', 'p1', 'primary', 's2']

    # The two strings facing the street get a tag of their own.
    inst.add_tag_where("street", where_tags="p0 & (s0 | s1)", persist=True)
    print(sorted(inst.names_with_tag("street")))
    # ['p0_s0_beam', 'p0_s0_post', 'p0_s1_beam', 'p0_s1_post']
    # --8<-- [end:tags]


async def first_look(inst: Installation):
    # --8<-- [start:look]
    from wled_conductor import Colors

    await (
        inst.seg(where_tags="post", col=[Colors.Ivory], fx=0, bri=180)
        .seg(where_tags="beam", fx=inst.fx.Glitter(speed=60), pal=inst.palettes.Rainbow)
        .offsets("global_stagger", where_tags="beam")
        .seg(where_tags="street & beam", bri=255)
        .sync()
    )
    # --8<-- [end:look]


async def keep(inst: Installation):
    # --8<-- [start:keep]
    await inst.sync_save("dusk")
    # prints: Saved 'boundary:dusk' to preset id 3 on 2 controller(s): ['p0', 'p1']
    print(inst.sync_coverage())  # {} -- no controller is missing a synced preset
    # --8<-- [end:keep]


async def reconnect():
    # --8<-- [start:reconnect]
    inst = await Installation.load("pergola")
    print(inst.curr_layout)  # boundary -- remembered, and confirmed live
    await inst.seg(where_tags="street", bri=255).sync()  # names work straight away
    # --8<-- [end:reconnect]
    return inst
