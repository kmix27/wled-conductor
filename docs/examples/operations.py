"""Day-to-day operation examples (docs/guides/operations.md, concepts/drift.md).

tests/test_docs_examples.py runs these after the tutorial's setup. Before
`drift`, it changes p1's segment 5 behind the installation's back, the
way an edit in the WLED app would: grouping 3, effect 7.
"""

from wled_conductor import Installation


async def drift(inst: Installation):
    # --8<-- [start:drift]
    report = await inst.layout_drift("p1")
    print(report)
    # p1: layout 'boundary' (active) -- DRIFT
    #   note: compared against what was applied at ... (this session)
    #   p1_s0_beam:
    #     of: 0 -> 30 [info] -- an offset set by the look; the layout doesn't set one
    #   p1_s1_beam:
    #     of: 0 -> 38 [info] -- an offset set by the look; the layout doesn't set one
    #   p1_s2_beam:
    #     grp: 1 -> 3 [drift]
    #     of: 0 -> 45 [info] -- an offset set by the look; the layout doesn't set one
    #   p1_s3_beam:
    #     of: 0 -> 52 [info] -- an offset set by the look; the layout doesn't set one
    # --8<-- [end:drift]
    # --8<-- [start:drift_fields]
    beam = report["p1"].segments["p1_s2_beam"]
    print(beam["grp"].verdict, beam["grp"].a, beam["grp"].b)  # Verdict.DRIFT 1 3
    print(report["p1"].matches)  # False
    # --8<-- [end:drift_fields]


async def changes(inst: Installation):
    # --8<-- [start:changes_since]
    diff = await inst.p1.changes_since()
    names = {seg_id: name for name, seg_id in inst.p1.named_seg_index.items()}
    print(diff.summary(names=names))
    # before -> live (live)
    #   seg 5 (p1_s2_beam):
    #     grp: 1 -> 3 [drift]
    #     fx: 87 -> 7 [drift] -- Glitter -> Dynamic
    # --8<-- [end:changes_since]


async def reapply(inst: Installation):
    # --8<-- [start:reapply]
    await inst.set_layout("boundary").sync()
    print((await inst.layout_drift("p1"))["p1"].matches)  # True
    # --8<-- [end:reapply]


async def undo(inst: Installation):
    # --8<-- [start:undo]
    await inst.seg(where_tags="beam", bri=40).sync()
    print(inst.p0.state.seg[1].bri)  # 40
    await inst.revert()
    print(inst.p0.state.seg[1].bri)  # 255 -- back to before
    await inst.revert()
    print(inst.p0.state.seg[1].bri)  # 40 -- a revert is itself undoable
    # --8<-- [end:undo]


async def recover(inst: Installation):
    # --8<-- [start:recover]
    await inst.seg(where_tags="beam", fx=inst.fx.Rainbow(speed=40), pal=inst.palettes.Lava).sync()
    await inst.seg(where_tags="beam", fx=inst.fx.Breathe()).sync()  # tried something else
    print(inst.push_log(last=2))
    #   -2  ... sync  [boundary]  fx=Solid(speed=128, intensity=128), pal=Default
    #         | fx=Rainbow(speed=40, size=128), pal=Lava
    #   -1  ... sync  [boundary]  fx=Solid(speed=128, intensity=128), pal=Default
    #         | fx=Breathe(speed=40), pal=Lava
    # --8<-- [end:recover]
    # --8<-- [start:replay]
    await inst.replay(-2).sync_save("lava_rainbow", prepend_layout=False)
    # prints: Saved 'lava_rainbow' to preset id 4 on 2 controller(s): ['p0', 'p1']
    print(inst.p0.state.seg[1].fx)  # 9 -- Rainbow is back on the beams
    # --8<-- [end:replay]


async def hand_edit(inst: Installation):
    # --8<-- [start:hand_edit]
    from wled_conductor import ConfigChangedOnDisk

    try:
        inst.tag("p0_s0_post", "gate", persist=True)
    except ConfigChangedOnDisk:
        # The file was edited since it was loaded: reload, then redo it.
        inst = await Installation.load("pergola")
        await inst.set_layout("boundary").sync()
        inst.tag("p0_s0_post", "gate", persist=True)
    print(sorted(inst.names_with_tag("gate")))  # ['p0_s0_post']
    # --8<-- [end:hand_edit]
    return inst
