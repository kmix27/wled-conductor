"""Guide examples (docs/guides/*.md) and the home page's opening example.

tests/test_docs_examples.py runs each function after the tutorial's
setup (the pergola, `boundary` layout applied, `street` tags added).
"""

from wled_conductor import Installation


async def home():
    # --8<-- [start:home]
    from wled_conductor import Installation

    # Two controllers, p0 and p1, each wired to four strings of post and beam:
    inst = await Installation.load("pergola")

    await (
        inst.set_layout("boundary")  # split every string into its post and beam
        # Every beam on both controllers: the Rainbow palette
        # scrolling under white glitter.
        .seg(where_tags="beam", fx=inst.fx.Glitter(), pal=inst.palettes.Rainbow)
        .offsets("global_stagger", where_tags="beam")  # each beam a step behind the last
        .seg(where_tags="post & street", bri=255)  # brighter posts by the street
        .sync()  # one concurrent push
    )
    await inst.sync_save("rainbow wave", id=10)  # preset 10, on every controller

    # Any time later, even from a new session:
    await inst.state(ps=10).sync()  # the look, and its layout, on every controller
    # --8<-- [end:home]


# --- Addressing ---------------------------------------------------------

async def by_name(inst: Installation):
    # --8<-- [start:by_name]
    print(inst.select(seg_kwd="beam"))
    # ['p0_s0_beam', 'p0_s1_beam', 'p0_s2_beam', 'p0_s3_beam',
    #  'p1_s0_beam', 'p1_s1_beam', 'p1_s2_beam', 'p1_s3_beam']
    print(inst.select(seg_kwd="p1_s0"))                 # ['p1_s0_post', 'p1_s0_beam']
    print(inst.select(seg_kwd=["p0_s0", "p1_s3"]))
    # ['p0_s0_post', 'p0_s0_beam', 'p1_s3_post', 'p1_s3_beam']
    print(inst.select(seg_kwd="post", exclude_kwd="p1_"))
    # ['p0_s0_post', 'p0_s1_post', 'p0_s2_post', 'p0_s3_post']

    inst.seg(seg_kwd="beam", bri=200)                   # every beam
    inst.seg(seg_kwd="p1_", bri=90)                     # everything on p1
    inst.seg(seg_kwd=["_s0_", "_s3_"], bri=255)         # the end strings, both controllers
    inst.seg(seg_kwd="post", exclude_kwd="p1_", bri=0)  # posts, except on p1
    await inst.sync()
    # --8<-- [end:by_name]


async def by_tag(inst: Installation):
    # --8<-- [start:by_tag]
    print(inst.select(seg_tags=["street"]))
    # ['p0_s0_post', 'p0_s0_beam', 'p0_s1_post', 'p0_s1_beam']
    print(inst.select(seg_tags=["street", "beam"], tag_mode="all"))  # ['p0_s0_beam', 'p0_s1_beam']
    print(inst.select(where_tags="even & beam"))
    # ['p0_s0_beam', 'p0_s2_beam', 'p1_s0_beam', 'p1_s2_beam']
    print(inst.select(seg_kwd="beam", where_tags="street & odd"))  # ['p0_s1_beam']

    inst.seg(seg_tags=["street"], bri=255)                     # tagged street
    inst.seg(seg_tags=["street", "beam"], tag_mode="all", sx=200)  # street AND beam
    inst.seg(where_tags="(post | beam) & !street", bri=60)     # everything else
    inst.seg(where_tags="even & beam", fx=2)                   # beams on even strings
    await inst.sync()
    # --8<-- [end:by_tag]


async def tagging(inst: Installation):
    # --8<-- [start:tagging]
    inst.tag("p1_s3_post", "lamp")                     # this session only
    inst.tag("p1_s3_beam", "lamp", persist=True)       # saved in the config file
    print(sorted(inst.names_with_tag("lamp")))         # ['p1_s3_beam', 'p1_s3_post']
    inst.untag("p1_s3_post", "lamp")
    print(sorted(inst.names_with_tag("lamp")))         # ['p1_s3_beam']
    # --8<-- [end:tagging]


async def per_controller(inst: Installation):
    # --8<-- [start:per_controller]
    # Odd segment ids, on every controller:
    print(inst.select(seg_id="odd"))
    # ['p0_s0_beam', 'p0_s1_beam', 'p0_s2_beam', 'p0_s3_beam',
    #  'p1_s0_beam', 'p1_s1_beam', 'p1_s2_beam', 'p1_s3_beam']
    inst.p0.set_seg_kwargs(seg_id="odd", bri=30)  # odd segment ids on p0 only
    inst.p1.set_effect(9, seg_id="p1_s0_beam")   # one named segment on p1
    await inst.sync()
    # --8<-- [end:per_controller]


# --- Looks --------------------------------------------------------------

async def colors(inst: Installation):
    # --8<-- [start:colors]
    from wled_conductor import Color, Colors

    inst.seg(where_tags="post", col=[Colors.Ivory])          # a named color
    inst.seg(where_tags="beam", col=["#ff7f00", Colors.BLACK])  # hex, then a background
    inst.primary(Color(255, 40, 0), where_tags="street")     # only slot 0, keep the rest
    inst.secondary(Colors.MidnightBlue, where_tags="beam")   # only slot 1
    await inst.sync()
    # --8<-- [end:colors]


async def find_colors(inst: Installation):
    # --8<-- [start:find_colors]
    from wled_conductor import Colors

    print(Colors.Amber.value.hex)  # #feb308
    print(sorted(c.name for c in Colors if c.name.startswith("Teal")))
    # ['Teal', 'TealBlue', 'TealGreen', 'Tealish', 'TealishGreen']
    # --8<-- [end:find_colors]


async def effects(inst: Installation):
    # --8<-- [start:effects]
    rainbow = inst.fx.Rainbow(speed=40, size=200)
    print(rainbow)  # Rainbow(speed=40, size=200)
    print(inst.p0.fx.seg_fields(rainbow))  # {'fx': 9, 'sx': 40, 'ix': 200}

    inst.eff(rainbow, where_tags="beam")             # every beam, every controller
    inst.seg(where_tags="post", fx=rainbow, pal=inst.palettes.Party)  # with other fields
    inst.speed(80, where_tags="beam")                # one slot on its own: seg(sx=80, ...)
    await inst.sync()
    # --8<-- [end:effects]


async def palettes(inst: Installation):
    # --8<-- [start:palettes]
    inst.pal(inst.palettes.Lava, where_tags="beam")                # every beam, every controller
    inst.seg(where_tags="post", pal=inst.palettes["Red & Blue"])  # by WLED's name
    await inst.sync()

    print(inst.p0.palettes.id_of(inst.palettes.Lava))  # 8
    print(inst.p0.palettes[16])  # <Palette RedAndBlue (builtin)>
    inst.palettes.show(inst.palettes.Lava)  # in a notebook: Lava's color strip, id and kind
    # --8<-- [end:palettes]


async def motion(inst: Installation):
    # --8<-- [start:offsets]
    inst.offsets("stagger", where_tags="beam")            # climbs per controller
    inst.offsets("global_stagger", where_tags="beam")     # climbs across both
    inst.offsets("random", where_tags="post")             # each post its own
    inst.offsets("default", where_tags="post")            # back to 0
    await inst.sync()
    # --8<-- [end:offsets]


async def brightness(inst: Installation):
    # --8<-- [start:brightness]
    inst.bri(160)                              # master brightness, every controller
    inst.seg(where_tags="street", bri=255)     # per segment, on top of master
    inst.state(transition=5 * 10)              # 5-second crossfades from now on
    await inst.sync()
    # --8<-- [end:brightness]


async def try_it(inst: Installation):
    # --8<-- [start:demo_sync]
    # Show a look for 10 seconds, then put everything back.
    await inst.seg(where_tags="beam", fx=1).demo_sync(10)
    # --8<-- [end:demo_sync]


# --- Layouts ------------------------------------------------------------

async def switch(inst: Installation):
    # --8<-- [start:switch]
    breathe = inst.fx.Breathe()
    await inst.set_layout("string").seg(fx=breathe).sync()   # whole strings
    await inst.set_layout("boundary").sync()                 # posts and beams again
    # --8<-- [end:switch]


async def overlays(inst: Installation):
    # --8<-- [start:overlays]
    from wled_conductor import Colors

    await (
        inst.set_layout("boundary_string_overlay")
        .seg(where_tags="primary & post", col=[Colors.Ivory], fx=0)
        .seg(where_tags="primary & beam", col=[Colors.Amber], fx=0)
        .seg(seg_tags=["overlay"], fx=inst.fx.Scan(), bm=1)
        .sync()
    )
    print(sorted(inst.names_with_tag("overlay"))[:2])
    # ['p0_s0_overlay', 'p0_s1_overlay']
    # --8<-- [end:overlays]


async def plan(inst: Installation):
    # --8<-- [start:plan]
    plan = await inst.layout_plan("p0")
    plan.segment("p0_s0_post", start=(0, "bus_start"), end=(0, "beam_start"))
    # One sweep from string 0's beam through all of string 1:
    plan.segment("p0_street_arc", start=(0, "beam_start"), end=(2, "bus_start"),
                 overlay=True, overlay_bm=1)
    plan.segment("p0_s2_string", start=(2, "bus_start"), end=(3, "bus_start"))
    plan.segment("p0_s3_string", start=(3, "bus_start"), end=400)  # literal index
    plan.materialize("street_arc")
    inst.save_cfg()

    await inst.set_layout("street_arc", "p0").sync()  # p0 only; p1 keeps its layout
    print(inst.seg_idx["p0_street_arc"])  # {'cidx': 0, 'sidx': 1}
    print(sorted(inst.tags_for("p0_street_arc")))  # ['arc', 'p0', 'primary', 'street']
    # --8<-- [end:plan]


async def mixed(inst: Installation):
    # --8<-- [start:mixed]
    await inst.set_layout("street_arc", "p0").set_layout("string", "p1").sync()
    print(inst.p0.active_layout, inst.p1.active_layout)  # street_arc string
    # --8<-- [end:mixed]
