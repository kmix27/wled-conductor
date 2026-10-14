import pytest

from wled_conductor.installation import Installation
from conftest import make_json_blob


async def _install_two_bus(fake_wled, tmp_path, ip="10.0.0.120"):
    """One controller, two physical buses of 130 pixels each (global
    0-129 on pin:16, 130-259 on pin:17) -- enough to exercise same-bus and
    cross-bus spans."""
    fake_wled._blobs[ip] = make_json_blob(
        ip,
        n_seg=2,
        seg_len=130,
        buses=[
            {"pin": [16], "start": 0, "len": 130},
            {"pin": [17], "start": 130, "len": 130},
        ],
    )
    return await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )


async def test_segment_resolves_literal_ints_with_no_boundary_data(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")

    plan.segment("planter_front_bottom", start=50, end=175, tags={"bed"})

    entry = plan._entries[0]
    assert entry.name == "planter_front_bottom"
    assert (entry.segment.start, entry.segment.stop) == (50, 175)
    assert entry.tags == {"bed", "planter", "front", "bottom"}  # explicit + stem tags
    assert entry.segment.id == 0
    assert entry.segment.rev is False and entry.segment.mi is False and entry.segment.bm == 0


async def test_segment_resolves_label_against_bus(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    await install.mark_boundary("t0", "mid_branch_start", 40, seg_id=0)
    plan = await install.layout_plan("t0")

    plan.segment("branch", bus=0, start="mid_branch_start", end=130)

    entry = plan._entries[0]
    assert (entry.segment.start, entry.segment.stop) == (40, 130)


async def test_segment_resolves_cross_bus_tuple_addressing(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    await install.mark_bus_bounds("t0")
    plan = await install.layout_plan("t0")

    # "single": the whole controller, spanning both buses -- same shape
    # as the tree's real "single" layout.
    plan.segment("all", start=(0, "bus_start"), end=(1, "bus_end"))

    entry = plan._entries[0]
    # bus_end is inclusive as recorded; stop is exclusive, but the plan
    # doesn't adjust for that -- the caller picks the exact label/point
    # that gives the range they want, same as any other point.
    assert (entry.segment.start, entry.segment.stop) == (0, 259)


async def test_segment_without_bus_raises_for_bare_label(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    await install.mark_boundary("t0", "trunk_end", 39, seg_id=0)
    plan = await install.layout_plan("t0")

    with pytest.raises(ValueError, match="bus="):
        plan.segment("trunk", start=0, end="trunk_end")


async def test_segment_raises_on_unknown_label(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")

    with pytest.raises(KeyError):
        plan.segment("trunk", bus=0, start=0, end="nonexistent")


async def test_segment_raises_on_backwards_or_empty_span(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")

    with pytest.raises(ValueError, match="ascending"):
        plan.segment("bad", start=100, end=100)
    with pytest.raises(ValueError, match="ascending"):
        plan.segment("bad", start=100, end=50)


async def test_overlay_adds_sibling_entry_and_requires_overlay_bm(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")

    with pytest.raises(ValueError, match="overlay_bm"):
        plan.segment("trunk", start=0, end=40, overlay=True)

    plan.segment("trunk", start=0, end=40, tags={"trunk"}, overlay=True, overlay_bm=1)

    assert [e.name for e in plan._entries] == ["trunk", "trunk_overlay"]
    primary, overlay = plan._entries
    assert primary.tags == {"trunk", "primary"}
    assert primary.segment.bm == 0
    assert overlay.tags == {"trunk", "overlay"}
    assert overlay.segment.bm == 1
    assert (overlay.segment.start, overlay.segment.stop) == (0, 40)
    # ids stay ascending and unique across primary/overlay pairs.
    assert overlay.segment.id == primary.segment.id + 1


async def test_overrides_pass_through_to_the_segment(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")

    plan.segment("trunk", start=0, end=40, rev=True, grp=2, spc=1)

    seg = plan._entries[0].segment
    assert seg.rev is True
    assert seg.grp == 2
    assert seg.spc == 1


async def test_materialize_writes_into_controller_config(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")
    plan.segment("trunk", start=0, end=40, tags={"trunk"})
    plan.segment("branch", start=40, end=130, tags={"branch"})

    result = plan.materialize("custom")

    assert result is install
    entries = install.cfg.controllers["t0"].layouts["custom"]
    assert [e.name for e in entries] == ["trunk", "branch"]
    assert [e.as_tuple()[1].start for e in entries] == [0, 40]


async def test_materialize_registers_layout_for_set_layout(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")
    plan.segment("t0_s0_trunk", start=0, end=40)
    plan.segment("t0_s1_trunk", start=130, end=170)

    await plan.materialize("custom").set_layout("custom").sync()

    assert install._ctrl["t0"].active_layout == "custom"
    assert set(install.seg_idx) == {"t0_s0_trunk", "t0_s1_trunk"}
    assert install.names_with_tag("odd") == {"t0_s1_trunk"}


async def test_materialize_keeps_oversized_layout_in_cfg_but_unregistered(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    install._ctrl["t0"].maxseg_override = 1
    install._ctrl["t0"].info["leds"].pop("maxseg", None)
    plan = await install.layout_plan("t0")
    plan.segment("a", start=0, end=10)
    plan.segment("b", start=10, end=20)

    with pytest.warns(RuntimeWarning, match="maxseg"):
        plan.materialize("too_big")

    assert "too_big" in install.cfg.controllers["t0"].layouts
    assert "too_big" not in install.layouts.get("t0", {})


async def test_materialize_raises_for_unknown_controller(fake_wled, tmp_path):
    install = await _install_two_bus(fake_wled, tmp_path)
    plan = await install.layout_plan("t0")
    plan._ctrl_name = "nonexistent"

    with pytest.raises(ValueError, match="nonexistent"):
        plan.materialize("custom")
