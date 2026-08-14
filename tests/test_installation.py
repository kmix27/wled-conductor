import asyncio

import pytest

from wled_control.installation import Installation
from wled_control.models import Segment


# Two controllers sharing one installation, with segment names that overlap
# in a way that exercises cross-controller substring matching (both have a
# segment with "eave" in the name, on different controllers/ids).
FAKE_INSTALL = {
    "c0": {
        "ip": "10.0.0.10",
        "named_segments": [
            ("post_left", Segment(id=0, start=0, stop=50, rev=False, mi=False)),
            ("eave_north", Segment(id=1, start=50, stop=100, rev=False, mi=False)),
        ],
        "uniform_len_segs": False,
    },
    "c1": {
        "ip": "10.0.0.11",
        "named_segments": [
            ("eave_south", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
            ("ridge_top", Segment(id=1, start=80, stop=150, rev=False, mi=False)),
        ],
        "uniform_len_segs": False,
    },
}


async def test_create_merges_named_segments_across_controllers(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    assert set(install.seg_idx.keys()) == {
        "post_left",
        "eave_north",
        "eave_south",
        "ridge_top",
    }
    assert install.seg_idx["eave_north"] == {"cidx": 0, "sidx": 1}
    assert install.seg_idx["eave_south"] == {"cidx": 1, "sidx": 0}


async def test_seg_by_keyword_targets_only_matching_controllers(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    install.seg(seg_kwd="eave", bri=77)

    c0_cmd = install.c0.state.tocommand()
    c1_cmd = install.c1.state.tocommand()

    (c0_seg,) = c0_cmd["seg"]
    assert c0_seg["id"] == 1
    assert c0_seg["bri"] == 77

    (c1_seg,) = c1_cmd["seg"]
    assert c1_seg["id"] == 0
    assert c1_seg["bri"] == 77

    # post_left / ridge_top weren't matched by "eave" and shouldn't have
    # picked up a stray update.
    assert install.c0.state._seg_map[0]._updated == set()  # post_left
    assert install.c1.state._seg_map[1]._updated == set()  # ridge_top


async def test_eff_pal_speed_do_not_crash_and_reach_all_segments(fake_wled):
    # Regression test for the AttributeError bug: these used to blow up the
    # instant they were called because Device had no set_effect/set_pal/set_speed.
    install = await Installation.create(FAKE_INSTALL)
    install.eff(5).pal(3).speed(150)

    for dev in install.ctrl:
        for seg in dev.state.seg:
            cmd = seg.tocommand()
            assert cmd["fx"] == 5
            assert cmd["pal"] == 3
            assert cmd["sx"] == 150


async def test_eff_respects_seg_kwd(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    install.eff(9, seg_kwd="eave")

    c0_touched = [s.tocommand() for s in install.c0.state.seg if s.tocommand()]
    c1_touched = [s.tocommand() for s in install.c1.state.seg if s.tocommand()]

    assert len(c0_touched) == 1 and c0_touched[0]["id"] == 1 and c0_touched[0]["fx"] == 9
    assert len(c1_touched) == 1 and c1_touched[0]["id"] == 0 and c1_touched[0]["fx"] == 9


async def test_sync_pushes_all_controllers_concurrently(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    install.bri(99)
    results = await install.sync()
    assert len(results) == 2
    assert install.c0.state.bri == 99
    assert install.c1.state.bri == 99


async def test_revert_undoes_last_sync_on_every_controller(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    original_bri = install.c0.state.bri
    assert install.c1.state.bri == original_bri

    await install.bri(200).sync()
    assert install.c0.state.bri == 200
    assert install.c1.state.bri == 200

    await install.revert()
    assert install.c0.state.bri == original_bri
    assert install.c1.state.bri == original_bri


async def test_demo_sync_applies_then_backs_out_after_the_wait(fake_wled, monkeypatch):
    install = await Installation.create(FAKE_INSTALL)
    original_bri = install.c0.state.bri

    slept = []

    async def fake_sleep(seconds):
        # Assert mid-demo state *during* the wait, before demo_sync reverts.
        slept.append(seconds)
        assert install.c0.state.bri == 222
        assert install.c1.state.bri == 222

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    await install.bri(222).demo_sync(15)

    assert slept == [15]
    assert install.c0.state.bri == original_bri
    assert install.c1.state.bri == original_bri


async def test_demo_sync_still_reverts_if_the_wait_is_interrupted(fake_wled, monkeypatch):
    # Regression test for the try/finally: an exception during the wait
    # (simulating a cancelled task / Ctrl-C) must still trigger the revert
    # rather than leaving the installation stuck showing the demo state.
    install = await Installation.create(FAKE_INSTALL)
    original_bri = install.c0.state.bri

    async def fake_sleep(seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await install.bri(222).demo_sync(15)

    assert install.c0.state.bri == original_bri
    assert install.c1.state.bri == original_bri