"""One-controller examples (docs/guides/single-device.md).

tests/test_docs_examples.py runs these against one fake controller with
four 100-pixel strings, the same hardware as one side of the pergola.
"""


async def as_installation():
    # --8<-- [start:installation]
    from wled_conductor import Installation, InstallationConfig

    InstallationConfig.from_dict({"arch": {"ip": "192.0.2.20"}}).save("arch")
    inst = await Installation.load("arch")

    await inst.mark_bus_bounds("arch")
    await inst.mark_uniform_boundary("arch", "post_end", 39)
    await inst.mark_uniform_boundary("arch", "beam_start", 40)
    await inst.generate_layouts(overlay_bm=1)
    inst.save_cfg()

    await inst.set_layout("boundary").seg(where_tags="beam & odd", fx=9).sync()
    # --8<-- [end:installation]
    return inst


async def as_device():
    # --8<-- [start:device]
    from wled_conductor import Device

    d = await Device.create("192.0.2.20")
    print(len(d.state.seg), d.effects[:3])  # 8 ['Solid', 'Blink', 'Breathe']

    d.set_effect(2, seg_id="even").set_speed(80, seg_id="even")  # segment ids 0, 2, 4, ...
    d.set_seg_kwargs(seg_id=[1, 3], col=[[255, 120, 0]], bri=200)
    d.bri(180)
    await d.update()  # one request with everything queued
    # --8<-- [end:device]
