import asyncio
import re

import pytest
from wled import WLEDConnectionError

from wled_control.boundary_finder import BoundaryIndexStore
from wled_control.installation import Installation
from wled_control.models import Segment
from wled_control.segment_diff import Verdict
from wled_control.tag_query import TagQuerySyntaxError
from conftest import (
    _assert_black_between_each_light,
    _seg_state_sans_i,
    _spy_on_illuminate,
    make_json_blob,
)


# Two controllers sharing one installation, with segment names that overlap
# in a way that exercises cross-controller substring matching (both have a
# segment with "eave" in the name, on different controllers/ids).
FAKE_INSTALL = {
    "c0": {
        "ip": "10.0.0.10",
        "named_segments": {
            "main": [
                ("post_left", Segment(id=0, start=0, stop=50, rev=False, mi=False)),
                ("eave_north", Segment(id=1, start=50, stop=100, rev=False, mi=False)),
            ],
        },
    },
    "c1": {
        "ip": "10.0.0.11",
        "named_segments": {
            "main": [
                ("eave_south", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
                ("ridge_top", Segment(id=1, start=80, stop=150, rev=False, mi=False)),
            ],
        },
    },
}


async def create_installation(cfg, layout="main", **kwargs):
    """create() plus applying ``layout`` on every controller -- what the
    removed list-form named_segments used to do implicitly at create
    time, so tests that start from "segments are live" still can."""
    install = await Installation.create(cfg, **kwargs)
    await install.set_layout(layout).sync()
    return install


async def test_create_rejects_list_form_named_segments_before_connecting(fake_wled, monkeypatch):
    """List-form named_segments was removed (dict form is the only CFG
    shape): create() raises TypeError naming the controller, and does so
    before any controller is contacted -- not after a partial connect."""
    contacted = []
    real_init = fake_wled.__init__

    def spy_init(self, ip):
        contacted.append(ip)
        real_init(self, ip)

    monkeypatch.setattr(fake_wled, "__init__", spy_init)
    cfg = {
        "ok": {"ip": "10.0.0.30", "named_segments": {"main": []}},
        "old": {
            "ip": "10.0.0.31",
            "named_segments": [("a", Segment(id=0, start=0, stop=10))],
        },
    }
    with pytest.raises(TypeError, match=r"'old' named_segments is a list.*print_cfg_with_rebuilt_tags"):
        await Installation.create(cfg)
    assert contacted == []


async def test_create_ignores_leftover_uniform_len_segs_key(fake_wled):
    cfg = {"c0": {"ip": "10.0.0.32", "uniform_len_segs": True}}
    install = await Installation.create(cfg)
    assert install.failed == {}
    assert not hasattr(install.c0, "uniform_len_segs")


async def test_create_merges_named_segments_across_controllers(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    assert set(install.seg_idx.keys()) == {
        "post_left",
        "eave_north",
        "eave_south",
        "ridge_top",
    }
    assert install.seg_idx["eave_north"] == {"cidx": 0, "sidx": 1}
    assert install.seg_idx["eave_south"] == {"cidx": 1, "sidx": 0}


async def test_seg_by_keyword_targets_only_matching_controllers(fake_wled):
    install = await create_installation(FAKE_INSTALL)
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
    install = await create_installation(FAKE_INSTALL)
    install.eff(5).pal(3).speed(150)

    for dev in install.ctrl:
        for seg in dev.state.seg:
            cmd = seg.tocommand()
            assert cmd["fx"] == 5
            assert cmd["pal"] == 3
            assert cmd["sx"] == 150


async def test_eff_respects_seg_kwd(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    install.eff(9, seg_kwd="eave")

    c0_touched = [s.tocommand() for s in install.c0.state.seg if s.tocommand()]
    c1_touched = [s.tocommand() for s in install.c1.state.seg if s.tocommand()]

    assert len(c0_touched) == 1 and c0_touched[0]["id"] == 1 and c0_touched[0]["fx"] == 9
    assert len(c1_touched) == 1 and c1_touched[0]["id"] == 0 and c1_touched[0]["fx"] == 9


async def test_offsets_rejects_unknown_mode(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    with pytest.raises(ValueError):
        install.offsets(mode="nonsense")


async def test_offsets_default_zeroes_every_matched_segment(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    install.seg(of=7)  # non-zero baseline so "default" is observably a change

    install.offsets()  # mode="default"

    for dev in install.ctrl:
        for seg in dev.state.seg:
            assert seg.of == 0


async def test_offsets_default_respects_seg_kwd(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    install.seg(of=7)

    install.offsets(seg_kwd="eave")

    assert install.c0.state.seg[0].of == 7  # post_left: not "eave"-matched
    assert install.c0.state.seg[1].of == 0  # eave_north: reset
    assert install.c1.state.seg[0].of == 0  # eave_south: reset
    assert install.c1.state.seg[1].of == 7  # ridge_top: not "eave"-matched


async def test_offsets_random_stays_within_each_segments_length(fake_wled):
    install = await create_installation(FAKE_INSTALL)

    install.offsets(mode="random")

    for dev in install.ctrl:
        for seg in dev.state.seg:
            assert 0 <= seg.of < seg.len


async def test_offsets_stagger_restarts_the_climb_on_each_controller(fake_wled):
    # c0: two 50px segments; c1: an 80px and a 70px segment -- lengths
    # differ across (and within) controllers, so each offset must come
    # from that segment's own len, not a shared constant.
    install = await create_installation(FAKE_INSTALL)

    install.offsets(mode="stagger")

    assert install.c0.state.seg[0].of == 0
    assert install.c0.state.seg[1].of == 25
    assert install.c1.state.seg[0].of == 0
    assert install.c1.state.seg[1].of == 35


async def test_offsets_reverse_stagger_flips_the_climb_per_controller(fake_wled):
    install = await create_installation(FAKE_INSTALL)

    install.offsets(mode="reverse_stagger")

    assert install.c0.state.seg[0].of == 25
    assert install.c0.state.seg[1].of == 0
    assert install.c1.state.seg[0].of == 40
    assert install.c1.state.seg[1].of == 0


async def test_offsets_global_stagger_runs_once_across_controllers(fake_wled):
    # Ordered (c0, id0), (c0, id1), (c1, id0), (c1, id1) -- one climb of 4,
    # not two climbs of 2 the way plain "stagger" would run it.
    install = await create_installation(FAKE_INSTALL)

    install.offsets(mode="global_stagger")

    assert install.c0.state.seg[0].of == 0
    assert install.c0.state.seg[1].of == 12
    assert install.c1.state.seg[0].of == 40
    assert install.c1.state.seg[1].of == 52


async def test_offsets_global_reverse_stagger_runs_once_across_controllers(fake_wled):
    install = await create_installation(FAKE_INSTALL)

    install.offsets(mode="global_reverse_stagger")

    assert install.c0.state.seg[0].of == 38
    assert install.c0.state.seg[1].of == 25
    assert install.c1.state.seg[0].of == 20
    assert install.c1.state.seg[1].of == 0


async def test_sync_pushes_all_controllers_concurrently(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    install.bri(99)
    results = await install.sync()
    assert len(results) == 2
    assert install.c0.state.bri == 99
    assert install.c1.state.bri == 99


async def test_revert_undoes_last_sync_on_every_controller(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    original_bri = install.c0.state.bri
    assert install.c1.state.bri == original_bri

    await install.bri(200).sync()
    assert install.c0.state.bri == 200
    assert install.c1.state.bri == 200

    await install.revert()
    assert install.c0.state.bri == original_bri
    assert install.c1.state.bri == original_bri


async def test_demo_sync_applies_then_backs_out_after_the_wait(fake_wled, monkeypatch):
    install = await create_installation(FAKE_INSTALL)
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
    install = await create_installation(FAKE_INSTALL)
    original_bri = install.c0.state.bri

    async def fake_sleep(seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await install.bri(222).demo_sync(15)

    assert install.c0.state.bri == original_bri
    assert install.c1.state.bri == original_bri


def _permanently_unreachable(ip: str) -> dict:
    """A fake blob whose every /json/fxdata/presets request always raises
    WLEDConnectionError -- simulates a controller that's actually offline.
    (Since 2026-08-27, Device.create() fetches these sequentially on one
    connection -- see _fetch_sequential in test_async.py -- so there's no
    separate "chokes on simultaneous connections" case to distinguish here
    any more; every failure this simulates lands on Installation.
    _create_one()'s own outer retry, below.)"""
    blob = make_json_blob(ip)
    blob["_fail_with"] = {
        uri: WLEDConnectionError(f"simulated permanent failure for {uri}")
        for uri in ("/json", "/json/fxdata", "/presets.json")
    }
    return blob


async def test_create_retries_unreachable_controller_then_gives_up(fake_wled, monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    ip = "10.0.0.80"
    fake_wled._blobs[ip] = _permanently_unreachable(ip)

    with pytest.warns(RuntimeWarning, match="unreachable"):
        inst = await Installation.create({"down": {"ip": ip}}, retries=2, retry_delay=5.0)

    # 2 retries -> exactly 2 delays between the 3 total attempts.
    assert slept == [5.0, 5.0]
    assert inst.ctrl == []
    assert set(inst.failed.keys()) == {"down"}
    assert isinstance(inst.failed["down"], WLEDConnectionError)
    assert not hasattr(inst, "down")


async def test_create_builds_partial_installation_when_one_controller_unreachable(
    fake_wled, monkeypatch
):
    async def fake_sleep(seconds):
        return None

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    up_ip = "10.0.0.81"
    down_ip = "10.0.0.82"
    fake_wled._blobs[up_ip] = make_json_blob(up_ip)
    fake_wled._blobs[down_ip] = _permanently_unreachable(down_ip)

    with pytest.warns(RuntimeWarning, match="unreachable"):
        inst = await Installation.create(
            {"up": {"ip": up_ip}, "down": {"ip": down_ip}}, retries=1, retry_delay=0.01
        )

    assert len(inst.ctrl) == 1
    assert hasattr(inst, "up")
    assert not hasattr(inst, "down")
    assert set(inst.failed.keys()) == {"down"}


async def test_create_does_not_retry_or_absorb_non_connection_errors(fake_wled, monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    ip = "10.0.0.83"
    fake_wled._blobs[ip] = make_json_blob(ip)
    fake_wled._blobs[ip]["_fail_with"] = {"/json": ValueError("not a connection problem")}

    with pytest.raises(ValueError):
        await Installation.create({"broken": {"ip": ip}}, retries=2, retry_delay=0.01)

    # A non-WLEDConnectionError must propagate immediately, not get retried
    # or silently absorbed into `failed`.
    assert slept == []


# --- roadmap item 3: segment-boundary index store integration ---


async def test_mark_boundary_and_get_boundaries_round_trip(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_boundary("c0", "branch_fork", 47)
    await install.mark_boundary("c0", "trunk_base", 0)

    assert await install.get_boundaries("c0") == {
        "branch_fork": {"local": 47, "global": 47},
        "trunk_base": {"local": 0, "global": 0},
    }
    assert await install.get_boundaries("c1") == {}


async def test_mark_boundary_survives_installation_reinit(fake_wled, tmp_path):
    path = tmp_path / "boundaries.json"
    install1 = await create_installation(FAKE_INSTALL, boundary_store_path=path)
    await install1.mark_boundary("c0", "branch_fork", 47)

    # A brand new Installation, same config, same store path -- simulates a
    # kernel restart / notebook re-run. The whole point of keying by
    # hardware identity: this must not depend on any in-memory state from
    # install1.
    install2 = await create_installation(FAKE_INSTALL, boundary_store_path=path)
    assert await install2.get_boundaries("c0") == {"branch_fork": {"local": 47, "global": 47}}


async def test_boundary_store_defaults_to_home_dir_when_no_path_given(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    assert install.boundaries.path == BoundaryIndexStore().path


async def test_mark_boundary_warns_on_apparent_hardware_swap(fake_wled, tmp_path):
    path = tmp_path / "boundaries.json"
    install1 = await create_installation(FAKE_INSTALL, boundary_store_path=path)
    await install1.mark_boundary("c0", "branch_fork", 47)

    # Simulate physically replacing the controller at "c0": same name in
    # config, same IP even, but a different board -> different mac.
    c0_ip = FAKE_INSTALL["c0"]["ip"]
    fake_wled._blobs[c0_ip]["info"]["mac"] = "swappedboard"

    install2 = await create_installation(FAKE_INSTALL, boundary_store_path=path)
    with pytest.warns(RuntimeWarning, match="may have been swapped"):
        await install2.mark_boundary("c0", "branch_fork", 99)

    # Old record preserved untouched, reachable for a manual rekey() --
    # not silently merged or discarded.
    matches = install2.boundaries.find_by_name("c0")
    assert len(matches) == 2
    assert await install1.get_boundaries("c0") == {"branch_fork": {"local": 47, "global": 47}}
    assert await install2.get_boundaries("c0") == {"branch_fork": {"local": 99, "global": 99}}


async def test_mark_boundary_scopes_same_label_by_physical_bus_not_segment(fake_wled, tmp_path):
    # Regression test for the reported bug: BoundaryIndexStore used to
    # record a label with no notion of which physical string/bus it was
    # found on, so the same label recorded via two different segments on
    # the same controller silently clobbered -- even when those segments
    # actually live on two different physical strings. Set up one
    # controller with two physical buses and mark the same label through
    # each one's segment.
    ip = "10.0.0.90"
    fake_wled._blobs[ip] = make_json_blob(
        ip,
        n_seg=2,
        seg_len=130,
        buses=[
            {"pin": [16], "start": 0, "len": 130},
            {"pin": [17], "start": 130, "len": 130},
        ],
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )

    # seg 0 (global 0-129) lives on bus pin:16; seg 1 (global 130-259)
    # lives on bus pin:17 -- same label marked through each.
    await install.mark_boundary("t0", "trunk_end", 41, seg_id=0)
    await install.mark_boundary("t0", "trunk_end", 12, seg_id=1)

    assert await install.get_boundaries("t0", seg_id=0) == {
        "trunk_end": {"local": 41, "global": 41}
    }
    assert await install.get_boundaries("t0", seg_id=1) == {
        "trunk_end": {"local": 12, "global": 142}
    }
    assert install.get_boundaries_all("t0") == {
        "pin:16": {"trunk_end": {"local": 41, "global": 41}},
        "pin:17": {"trunk_end": {"local": 12, "global": 142}},
    }


async def test_mark_bus_bounds_marks_start_and_end_for_every_bus(fake_wled, tmp_path):
    # Two buses of different lengths -- catches an off-by-one that a
    # uniform "same length everywhere" fixture would hide (this is a
    # regression case for the user's real bug: mark_uniform_boundary
    # resolving a boundary through a segment's start offset let a
    # local index one past a bus's actual last pixel silently resolve to
    # the *next* bus's global range instead of erroring cleanly, or error
    # confusingly far from the value that was actually wrong).
    ip = "10.0.0.91"
    fake_wled._blobs[ip] = make_json_blob(
        ip,
        n_seg=2,
        seg_len=130,
        buses=[
            {"pin": [16], "start": 0, "len": 130},
            {"pin": [17], "start": 130, "len": 91},
        ],
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )

    await install.mark_bus_bounds("t0")

    assert install.get_boundaries_all("t0") == {
        "pin:16": {
            "bus_start": {"local": 0, "global": 0},
            "bus_end": {"local": 129, "global": 129},
        },
        "pin:17": {
            "bus_start": {"local": 0, "global": 130},
            "bus_end": {"local": 90, "global": 220},
        },
    }


async def test_mark_bus_bounds_uses_custom_labels(fake_wled, tmp_path):
    ip = "10.0.0.92"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=50, buses=[{"pin": [4], "start": 0, "len": 50}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )

    await install.mark_bus_bounds(
        "t0", start_label="string_start", end_label="string_end"
    )

    assert install.get_boundaries_all("t0") == {
        "pin:4": {
            "string_start": {"local": 0, "global": 0},
            "string_end": {"local": 49, "global": 49},
        }
    }


async def test_mark_bus_bounds_fetches_buses_lazily(fake_wled, tmp_path):
    ip = "10.0.0.93"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=20, buses=[{"pin": [5], "start": 0, "len": 20}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    device = install._ctrl["t0"]
    assert device.buses is None  # not fetched at create() time

    await install.mark_bus_bounds("t0")

    assert device.buses is not None
    assert install.get_boundaries_all("t0")["pin:5"]["bus_end"] == {
        "local": 19,
        "global": 19,
    }


async def test_generate_segment_config_reconstructs_real_world_boundary_pattern(
    fake_wled, tmp_path
):
    # Mirrors the actual pattern recorded on the tree install: trunk_start
    # and upper_branch_end were never separately marked because they're
    # identical to bus_start/bus_end -- the fencepost walk has to fall
    # back to the bus sentinels for those, not just pair up explicit
    # <stem>_start/<stem>_end labels.
    ip = "10.0.0.94"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=130, buses=[{"pin": [16], "start": 0, "len": 130}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")
    await install.mark_boundary("t0", "trunk_end", 39)
    await install.mark_boundary("t0", "mid_branch_start", 40)
    await install.mark_boundary("t0", "mid_branch_end", 79)
    await install.mark_boundary("t0", "upper_branch_start", 80)

    lines = await install._generate_segment_config("t0")

    assert lines == [
        '("t0_s0_trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False, bm=0), '
        "{'even', 's0', 't0', 'trunk'})",
        '("t0_s0_mid_branch", Segment(id=1, start=40, stop=80, rev=False, mi=False, bm=0), '
        "{'branch', 'even', 'mid', 's0', 't0'})",
        '("t0_s0_upper_branch", Segment(id=2, start=80, stop=130, rev=False, mi=False, bm=0), '
        "{'branch', 'even', 's0', 't0', 'upper'})",
    ]


async def test_generate_segment_config_scaffolds_placeholder_for_unmarked_bus(
    fake_wled, tmp_path
):
    ip = "10.0.0.95"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=50, buses=[{"pin": [7], "start": 0, "len": 50}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")  # no interior landmarks marked

    lines = await install._generate_segment_config("t0")

    assert lines == [
        '("t0_s0_unnamed", Segment(id=0, start=0, stop=50, rev=False, mi=False, bm=0), '
        "{'even', 's0', 't0', 'unnamed'})",
    ]


async def test_generate_segment_config_orders_strings_by_global_start_not_pin(
    fake_wled, tmp_path
):
    # Higher pin number, lower global start -- string index must follow
    # ascending global start (the order actually configured in WLED), not
    # pin number or list order.
    ip = "10.0.0.96"
    fake_wled._blobs[ip] = make_json_blob(
        ip,
        n_seg=1,
        seg_len=50,
        buses=[
            {"pin": [9], "start": 50, "len": 50},
            {"pin": [3], "start": 0, "len": 50},
        ],
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")

    lines = await install._generate_segment_config("t0")

    assert lines == [
        '("t0_s0_unnamed", Segment(id=0, start=0, stop=50, rev=False, mi=False, bm=0), '
        "{'even', 's0', 't0', 'unnamed'})",
        '("t0_s1_unnamed", Segment(id=1, start=50, stop=100, rev=False, mi=False, bm=0), '
        "{'odd', 's1', 't0', 'unnamed'})",
    ]


async def test_generate_segment_config_skips_non_conforming_label_with_warning(
    fake_wled, tmp_path
):
    ip = "10.0.0.97"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=50, buses=[{"pin": [8], "start": 0, "len": 50}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")
    await install.mark_boundary("t0", "knot_hole", 25)  # doesn't fit <stem>_start/_end

    with pytest.warns(RuntimeWarning, match="knot_hole"):
        lines = await install._generate_segment_config("t0")

    assert not any("knot_hole" in line for line in lines)
    assert lines == [
        '("t0_s0_unnamed", Segment(id=0, start=0, stop=50, rev=False, mi=False, bm=0), '
        "{'even', 's0', 't0', 'unnamed'})",
    ]


async def test_generate_segment_config_names_ambiguous_region_from_both_stems(fake_wled, tmp_path):
    # Two unrelated real landmarks with a gap between them and no shared
    # stem -- neither side is the bus sentinel, so this can't be resolved
    # to one clean region name. Should still produce something usable
    # (not silently drop the region) and warn about the ambiguity.
    ip = "10.0.0.98"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=50, buses=[{"pin": [6], "start": 0, "len": 50}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")
    await install.mark_boundary("t0", "foo_end", 20)
    await install.mark_boundary("t0", "bar_start", 25)

    with pytest.warns(RuntimeWarning, match="ambiguous"):
        lines = await install._generate_segment_config("t0")

    assert any("t0_s0_foo_to_bar" in line for line in lines)


async def test_generate_installation_config_returns_dict_of_lines_per_controller(
    fake_wled, tmp_path
):
    install = await create_installation(FAKE_INSTALL, boundary_store_path=tmp_path / "b.json")
    await install.mark_bus_bounds("c0")
    await install.mark_bus_bounds("c1")

    per_ctrl = await install._generate_installation_config()

    assert set(per_ctrl.keys()) == {"c0", "c1"}
    assert per_ctrl["c0"] == [
        '("c0_s0_unnamed", Segment(id=0, start=0, stop=260, rev=False, mi=False, bm=0), '
        "{'c0', 'even', 's0', 'unnamed'})",
    ]
    assert per_ctrl["c1"] == [
        '("c1_s0_unnamed", Segment(id=0, start=0, stop=260, rev=False, mi=False, bm=0), '
        "{'c1', 'even', 's0', 'unnamed'})",
    ]


async def test_print_segment_config_prints_and_returns_the_same_text(
    fake_wled, tmp_path, capsys
):
    ip = "10.0.0.99"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=50, buses=[{"pin": [4], "start": 0, "len": 50}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")

    result = await install.print_segment_config("t0")

    expected = (
        "named_segments = {\n"
        '    "boundary": [\n'
        '        ("t0_s0_unnamed", Segment(id=0, start=0, stop=50, rev=False, mi=False, bm=0), '
        "{'even', 's0', 't0', 'unnamed'}),\n"
        "    ],\n"
        "}"
    )
    assert result == expected
    assert capsys.readouterr().out.strip() == expected


async def test_print_installation_config_prints_and_returns_full_cfg_dict(
    fake_wled, tmp_path, capsys
):
    install = await Installation.create(FAKE_INSTALL, boundary_store_path=tmp_path / "b.json")
    await install.mark_bus_bounds("c0")
    await install.mark_bus_bounds("c1")

    result = await install.print_installation_config()

    assert result.startswith("CFG = {\n")
    assert '"c0": {' in result
    assert f'"ip": "{FAKE_INSTALL["c0"]["ip"]}"' in result
    assert '"c1": {' in result
    assert f'"ip": "{FAKE_INSTALL["c1"]["ip"]}"' in result
    assert "c0_s0_unnamed" in result
    assert "c1_s0_unnamed" in result
    # dict form only (list-form named_segments was removed), and the
    # split_segs()-only uniform_len_segs flag is no longer emitted.
    assert result.count('"named_segments": {') == 2
    assert result.count('"boundary": [') == 2
    assert '"named_segments": [' not in result
    assert "uniform_len_segs" not in result
    assert capsys.readouterr().out.strip() == result


async def test_print_installation_config_output_round_trips_through_create(
    fake_wled, tmp_path
):
    """The printed CFG is valid input to create() as-is: evaluated, it
    registers one "boundary" layout per controller."""
    install = await Installation.create(FAKE_INSTALL, boundary_store_path=tmp_path / "b.json")
    await install.mark_bus_bounds("c0")
    await install.mark_bus_bounds("c1")

    text = await install.print_installation_config()
    scope = {"Segment": Segment}
    exec(text, scope)
    rebuilt = await Installation.create(scope["CFG"], boundary_store_path=tmp_path / "b.json")

    assert set(rebuilt.layouts) == {"c0", "c1"}
    assert list(rebuilt.layouts["c0"]) == ["boundary"]
    [(name, seg, tags)] = rebuilt.layouts["c0"]["boundary"]
    assert name == "c0_s0_unnamed" and (seg.start, seg.stop) == (0, 260)


async def test_ruler_sweep_illuminates_then_restores_original_state(fake_wled, monkeypatch):
    install = await create_installation(FAKE_INSTALL)

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    original = _seg_state_sans_i(install.c0.state.seg[0])
    await install.ruler_sweep("c0", seg_id=0, start=0, stop=50, step=20, dwell=0.5)

    # Indices 0, 20, 40 -> one dwell sleep per illuminated index.
    assert slept == [0.5, 0.5, 0.5]
    # Restored to whatever the segment actually looked like before the
    # sweep started, not hard-coded black.
    assert _seg_state_sans_i(install.c0.state.seg[0]) == original


async def test_ruler_sweep_restores_original_state_even_if_interrupted(fake_wled, monkeypatch):
    install = await create_installation(FAKE_INSTALL)

    async def fake_sleep(seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    original = _seg_state_sans_i(install.c0.state.seg[0])
    with pytest.raises(asyncio.CancelledError):
        await install.ruler_sweep("c0", seg_id=0, start=0, stop=50, step=20, dwell=0.5)

    assert _seg_state_sans_i(install.c0.state.seg[0]) == original


async def test_ruler_sweep_restores_a_running_effect_not_just_black(fake_wled, monkeypatch):
    install = await create_installation(FAKE_INSTALL)
    device = install.c0

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    # Give the segment something distinctive running before the sweep --
    # not the fixture default, and not black -- so "restores original
    # state" is actually being exercised, not just coincidentally matching
    # an already-black/default segment.
    await device.set_effect(7, seg_id=0).set_speed(200, seg_id=0).update()
    original = _seg_state_sans_i(device.state.seg[0])

    await install.ruler_sweep("c0", seg_id=0, start=0, stop=50, step=20, dwell=0)

    assert _seg_state_sans_i(device.state.seg[0]) == original
    assert device.state.seg[0].fx == 7
    assert device.state.seg[0].sx == 200


async def test_ruler_sweep_does_not_grow_device_state_history(fake_wled, monkeypatch):
    install = await create_installation(FAKE_INSTALL)
    device = install.c0

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)

    history_before = len(device.state_history)
    await install.ruler_sweep("c0", seg_id=0, start=0, stop=50, step=20, dwell=0)

    # None of the sweep's own illuminate/black/restore calls should have
    # landed on the undo stack -- Installation.revert()/Device.revert()
    # should see straight through to whatever was current before the
    # sweep, same as if it had never run.
    assert len(device.state_history) == history_before


async def test_ruler_sweep_blacks_out_previous_pixel_before_lighting_next(fake_wled, monkeypatch):
    install = await create_installation(FAKE_INSTALL)

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("wled_control.installation.asyncio.sleep", fake_sleep)
    calls = _spy_on_illuminate(install.c0)

    await install.ruler_sweep("c0", seg_id=0, start=0, stop=50, step=20, dwell=0)

    _assert_black_between_each_light(calls)
    assert [c[0] for c in calls[0::2]] == [0, 20, 40]


# --- roadmap item 3: bisection helper ---


def _oracle_ask(target: int):
    """A fake `ask` that answers as if searching for `target` -- 'y' once
    the lit index is at or past it, 'n' otherwise. Parses the index straight
    out of the prompt text so it doesn't need to duplicate bisect_boundary's
    own midpoint math."""

    def ask(prompt: str) -> str:
        mid = int(re.search(r"idx=(\d+)", prompt).group(1))
        return "y" if mid >= target else "n"

    return ask


@pytest.mark.parametrize("target", [0, 1, 23, 49])
async def test_bisect_boundary_converges_to_target_index(fake_wled, target):
    install = await create_installation(FAKE_INSTALL)
    idx = await install.bisect_boundary(
        "c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(target)
    )
    assert idx == target


async def test_bisect_boundary_records_when_label_given(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, boundary_store_path=tmp_path / "boundaries.json"
    )
    idx = await install.bisect_boundary(
        "c0", "branch_fork", seg_id=0, start=0, stop=50, ask=_oracle_ask(23)
    )
    assert idx == 23
    assert await install.get_boundaries("c0") == {"branch_fork": {"local": 23, "global": 23}}


async def test_bisect_boundary_does_not_record_without_a_label(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(23))
    assert await install.get_boundaries("c0") == {}


async def test_bisect_boundary_quit_aborts_and_returns_none(fake_wled):
    install = await create_installation(FAKE_INSTALL)

    idx = await install.bisect_boundary(
        "c0", "branch_fork", seg_id=0, start=0, stop=50, ask=lambda prompt: "q"
    )

    assert idx is None
    assert await install.get_boundaries("c0") == {}


async def test_bisect_boundary_restores_original_state_on_convergence(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    original = _seg_state_sans_i(install.c0.state.seg[0])
    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(23))
    assert _seg_state_sans_i(install.c0.state.seg[0]) == original


async def test_bisect_boundary_restores_original_state_on_abort(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    original = _seg_state_sans_i(install.c0.state.seg[0])
    await install.bisect_boundary(
        "c0", seg_id=0, start=0, stop=50, ask=lambda prompt: "q"
    )
    assert _seg_state_sans_i(install.c0.state.seg[0]) == original


async def test_bisect_boundary_restores_a_running_effect_not_just_black(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    device = install.c0
    await device.set_effect(9, seg_id=0).set_speed(150, seg_id=0).update()
    original = _seg_state_sans_i(device.state.seg[0])

    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(23))

    assert _seg_state_sans_i(device.state.seg[0]) == original
    assert device.state.seg[0].fx == 9
    assert device.state.seg[0].sx == 150


async def test_bisect_boundary_does_not_grow_device_state_history(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    device = install.c0

    history_before = len(device.state_history)
    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(23))

    assert len(device.state_history) == history_before


async def test_bisect_boundary_rejects_empty_search_range(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    with pytest.raises(ValueError):
        await install.bisect_boundary("c0", seg_id=0, start=10, stop=10)


async def test_bisect_boundary_reprompts_on_unrecognized_input(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    call_count = 0

    def ask(prompt: str) -> str:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return "maybe?"  # invalid -- must be reprompted, not crash
        return "y"  # answers "y" to everything thereafter -> converges to 0

    idx = await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=ask)

    assert idx == 0
    # A clean run over a 50-wide range takes ~6 steps; this took at least
    # one extra call to recover from the invalid answer.
    assert call_count > 6


async def test_bisect_boundary_blacks_out_previous_midpoint_before_lighting_next(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    calls = _spy_on_illuminate(install.c0)

    await install.bisect_boundary("c0", seg_id=0, start=0, stop=50, ask=_oracle_ask(23))

    _assert_black_between_each_light(calls)


# --- _generate_basic_layout_records()/print_basic_layouts()/set_layout() ---
#
# Shared fixture: one controller, one 130px bus, boundary-marked the same
# way as the real tree install -- regions t0_s0_trunk (0,40),
# t0_s0_mid_branch (40,80), t0_s0_upper_branch (80,130), all
# pixel-adjacent. The device starts with whatever make_json_blob's default
# n_seg=1 segment is (one full-width segment, id=0, start=0, stop=130)
# since no "named_segments" is passed at create() time.

async def _tree_install(fake_wled, tmp_path, ip="10.0.3.50", maxseg: int | None = 32):
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=130, buses=[{"pin": [16], "start": 0, "len": 130}], maxseg=maxseg
    )
    install = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")
    await install.mark_boundary("t0", "trunk_end", 39)
    await install.mark_boundary("t0", "mid_branch_start", 40)
    await install.mark_boundary("t0", "mid_branch_end", 79)
    await install.mark_boundary("t0", "upper_branch_start", 80)
    return install


async def test_generate_basic_layout_records_single_bus_all_five_patterns(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)

    layouts = await install._generate_basic_layout_records("t0", overlay_bm=3)

    # Roadmap item 5 (tagging): every record now carries a 6th `tags`
    # element -- {"primary"} for plain/non-overlay segments, {"overlay"}
    # for every overlay segment this generator auto-tags. Every primary
    # entry also explicitly carries bm=0 (rather than None) so a layout
    # switch can't silently inherit a stale blend mode WLED left on that
    # segment id from a previous, overlay-using layout.
    assert layouts["string"] == [
        ("t0_s0_string", 0, 0, 130, 0, {"primary"}),
    ]
    assert layouts["boundary"] == [
        ("t0_s0_trunk", 0, 0, 40, 0, {"primary"}),
        ("t0_s0_mid_branch", 1, 40, 80, 0, {"primary"}),
        ("t0_s0_upper_branch", 2, 80, 130, 0, {"primary"}),
    ]
    assert layouts["string_overlay"] == [
        ("t0_s0_string", 0, 0, 130, 0, {"primary"}),
        ("t0_s0_overlay", 1, 0, 130, 3, {"overlay"}),
    ]
    assert layouts["boundary_string_overlay"] == [
        ("t0_s0_trunk", 0, 0, 40, 0, {"primary"}),
        ("t0_s0_mid_branch", 1, 40, 80, 0, {"primary"}),
        ("t0_s0_upper_branch", 2, 80, 130, 0, {"primary"}),
        ("t0_s0_overlay", 3, 0, 130, 3, {"overlay"}),
    ]
    assert layouts["boundary_overlay"] == [
        ("t0_s0_trunk", 0, 0, 40, 0, {"primary"}),
        ("t0_s0_trunk_overlay", 1, 0, 40, 3, {"overlay"}),
        ("t0_s0_mid_branch", 2, 40, 80, 0, {"primary"}),
        ("t0_s0_mid_branch_overlay", 3, 40, 80, 3, {"overlay"}),
        ("t0_s0_upper_branch", 4, 80, 130, 0, {"primary"}),
        ("t0_s0_upper_branch_overlay", 5, 80, 130, 3, {"overlay"}),
    ]


async def test_generate_basic_layout_records_unmarked_bus_string_and_boundary_both_whole(
    fake_wled, tmp_path
):
    ip = "10.0.3.60"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=50, buses=[{"pin": [7], "start": 0, "len": 50}]
    )
    install = await Installation.create({"t0": {"ip": ip}}, boundary_store_path=tmp_path / "b.json")
    await install.mark_bus_bounds("t0")  # no interior landmarks marked

    layouts = await install._generate_basic_layout_records("t0", overlay_bm=1)

    assert layouts["string"] == [("t0_s0_string", 0, 0, 50, 0, {"primary"})]
    assert layouts["boundary"] == [("t0_s0_unnamed", 0, 0, 50, 0, {"primary"})]


async def test_print_basic_layouts_prints_and_returns_named_segments_dict(
    fake_wled, tmp_path, capsys
):
    ip = "10.0.3.61"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=50, buses=[{"pin": [4], "start": 0, "len": 50}]
    )
    install = await Installation.create({"t0": {"ip": ip}}, boundary_store_path=tmp_path / "b.json")
    await install.mark_bus_bounds("t0")

    result = await install.print_basic_layouts("t0", overlay_bm=2)

    assert result.startswith("named_segments = {")
    for key in ("string", "boundary", "string_overlay", "boundary_string_overlay", "boundary_overlay"):
        assert f'"{key}":' in result
    assert "bm=2" in result
    assert capsys.readouterr().out.strip() == result


async def test_print_installation_basic_layouts_covers_every_controller(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, boundary_store_path=tmp_path / "b.json")
    await install.mark_bus_bounds("c0")
    await install.mark_bus_bounds("c1")

    result = await install.print_installation_basic_layouts(overlay_bm=1)

    assert '"c0": {' in result
    assert '"c1": {' in result
    assert result.count('"named_segments": {') == 2


async def test_create_with_dict_named_segments_registers_layouts_without_applying(fake_wled):
    ip = "10.0.3.70"
    layout_a = [("whole", Segment(id=0, start=0, stop=260, rev=False, mi=False))]
    layout_b = [
        ("half_a", Segment(id=0, start=0, stop=130, rev=False, mi=False)),
        ("half_b", Segment(id=1, start=130, stop=260, rev=False, mi=False)),
    ]
    conf = {
        "t0": {"ip": ip, "named_segments": {"layout_a": layout_a, "layout_b": layout_b}}
    }

    install = await Installation.create(conf)

    assert install.layouts["t0"]["layout_a"] == layout_a
    assert install.layouts["t0"]["layout_b"] == layout_b
    device = install._ctrl["t0"]
    # not auto-applied -- device keeps whatever segments it started with
    assert device.named_seg_index == {}
    assert [s.id for s in device.state.seg] == [0, 1]  # default fake blob's 2 segments


# --- set_layout(): local staging only, no I/O until sync() -----------------
#
# 2026-08-21 (round 2): set_layout() used to be async, fetching live state
# and diffing against it before pushing immediately -- which meant it
# couldn't chain the way .seg()/.state()/.bri() do (an un-awaited async
# call is a coroutine object, not an Installation). It's now a plain
# synchronous call that only stages local state; the push happens once, at
# the next sync(), which also merges in an explicit delete for every id
# above the layout's own count up to maxseg -- see set_layout()'s and
# Device.stage_layout()'s docstrings for why that's safe without ever
# reading live state.

async def test_set_layout_is_synchronous_and_stages_without_pushing(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    post_calls = []
    original_post_state = device.post_state

    async def spy_post_state(data=None):
        post_calls.append(data)
        return await original_post_state(data=data)

    device.post_state = spy_post_state
    install.layouts["t0"] = {
        "tree_lower": [
            ("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
        ]
    }

    result = install.set_layout("tree_lower")  # no await -- returns Installation directly

    assert result is install
    assert post_calls == []  # nothing pushed yet
    # staged locally already, though -- geometry, naming, and seg_idx are
    # all updated immediately, before anything is sent.
    assert device.state._seg_map[0].start == 0
    assert device.state._seg_map[0].stop == 80
    assert device.named_seg_index == {"tree_lower": 0}
    assert install.seg_idx["tree_lower"] == {"cidx": 0, "sidx": 0}


async def test_set_layout_chains_with_state_and_seg_in_a_single_push(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)
    layouts = await install._generate_basic_layout_records("t0", overlay_bm=3)
    install.layouts["t0"] = {
        "string": [
            (name, Segment(id=sid, start=start, stop=stop, rev=False, mi=False, bm=bm))
            for name, sid, start, stop, bm, _tags in layouts["string"]
        ]
    }
    device = install._ctrl["t0"]
    post_calls = []
    original_post_state = device.post_state

    async def spy_post_state(data=None):
        post_calls.append(data)
        return await original_post_state(data=data)

    device.post_state = spy_post_state

    # exactly the pattern that used to raise AttributeError ("'coroutine'
    # object has no attribute 'state'") when set_layout() was still async.
    await install.set_layout("string").state(ps=21).seg(seg_kwd="string", fx=7).sync()

    assert len(post_calls) == 1  # layout + appearance + state, one round trip
    assert device.state.ps == 21
    assert device.state._seg_map[0].fx == 7
    assert (device.state._seg_map[0].start, device.state._seg_map[0].stop) == (0, 130)


async def test_set_layout_deletes_segments_outside_target_range(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    # give the device a second, pre-existing segment (id=1) that the
    # target layout below doesn't mention at all.
    await device.post_state({"seg": [{"id": 1, "start": 0, "stop": 10}]})
    assert 1 in device.state._seg_map

    install.layouts["t0"] = {
        "tree_lower": [
            ("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
        ]
    }

    install.set_layout("tree_lower")
    await install.sync()

    assert set(device.state._seg_map.keys()) == {0}


async def test_set_layout_never_fetches_live_state(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    # an out-of-band segment this Installation's local model never learned
    # about -- the old live-diff design needed a fetch specifically to
    # notice this; the new design doesn't fetch at all, and still removes
    # it correctly, since it's covered by the always-deleted range above
    # the target layout's own segment count.
    fake_wled._blobs[device.ip]["state"]["seg"].append(
        {"id": 5, "start": 0, "stop": 5, "len": 5}
    )
    assert 5 not in device.state._seg_map  # not reflected locally

    status_update_calls = []
    original_status_update = device.status_update

    async def spy_status_update():
        status_update_calls.append(True)
        return await original_status_update()

    device.status_update = spy_status_update

    install.layouts["t0"] = {
        "tree_lower": [
            ("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
        ]
    }
    install.set_layout("tree_lower")
    await install.sync()

    assert status_update_calls == []  # never fetched live state
    assert set(device.state._seg_map.keys()) == {0}


async def test_set_layout_updates_named_seg_index_and_seg_idx_before_sync(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)
    install.layouts["t0"] = {
        "tree_lower": [
            ("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
        ]
    }

    install.set_layout("tree_lower")  # no await -- staged, not yet pushed

    device = install._ctrl["t0"]
    assert device.named_seg_index == {"tree_lower": 0}
    assert install.seg_idx["tree_lower"] == {"cidx": 0, "sidx": 0}
    assert device.n_seg == 1


async def test_set_layout_new_segments_inherit_running_appearance_by_default(fake_wled, tmp_path):
    # Bug report: a naked set_layout() that increases segment count (here,
    # id 0's whole-bus range fragmenting into trunk/mid_branch/
    # upper_branch) used to leave the new ids on WLED's own built-in
    # default (solid, orange) since nothing carried the running effect
    # forward for an id that never existed before. install.set_layout()
    # now seeds each new id's appearance from whichever old segment's
    # range it falls inside, by default.
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    device.state._seg_map[0].fx = 12
    device.state._seg_map[0].pal = 4
    layouts = await install._generate_basic_layout_records("t0", overlay_bm=3)
    install.layouts["t0"] = {
        "boundary": [
            (name, Segment(id=sid, start=start, stop=stop, rev=False, mi=False, bm=bm))
            for name, sid, start, stop, bm, _tags in layouts["boundary"]
        ]
    }

    install.set_layout("boundary")

    assert device.state._seg_map[1].fx == 12
    assert device.state._seg_map[1].pal == 4
    assert device.state._seg_map[2].fx == 12
    assert device.state._seg_map[2].pal == 4
    # a chained appearance call still overwrites the seeded value, since
    # it mutates the same staged Segment before the eventual push.
    install.seg(seg_kwd="t0_s0_mid_branch", fx=99)
    assert device.state._seg_map[1].fx == 99


async def test_set_layout_inherit_appearance_false_opts_out(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    device.state._seg_map[0].fx = 12
    layouts = await install._generate_basic_layout_records("t0", overlay_bm=3)
    install.layouts["t0"] = {
        "boundary": [
            (name, Segment(id=sid, start=start, stop=stop, rev=False, mi=False, bm=bm))
            for name, sid, start, stop, bm, _tags in layouts["boundary"]
        ]
    }

    install.set_layout("boundary", inherit_appearance=False)

    assert device.state._seg_map[1].fx is None
    assert device.state._seg_map[2].fx is None


async def test_set_layout_skips_controllers_without_that_layout(fake_wled, tmp_path):
    ip0 = "10.0.3.80"
    ip1 = "10.0.3.81"
    fake_wled._blobs[ip0] = make_json_blob(
        ip0, n_seg=1, seg_len=130, buses=[{"pin": [16], "start": 0, "len": 130}]
    )
    fake_wled._blobs[ip1] = make_json_blob(
        ip1, n_seg=1, seg_len=130, buses=[{"pin": [16], "start": 0, "len": 130}]
    )
    install = await Installation.create(
        {"t0": {"ip": ip0}, "t1": {"ip": ip1}},
        boundary_store_path=tmp_path / "boundaries.json",
    )
    install.layouts["t0"] = {
        "t0_only": [("whole_bus", Segment(id=0, start=0, stop=130, rev=False, mi=False))]
    }
    t1_seg_before = list(install._ctrl["t1"].state.seg)

    install.set_layout("t0_only")  # "t1" never had this layout registered

    assert install._ctrl["t1"].state.seg == t1_seg_before


async def test_set_layout_raises_when_layout_exceeds_maxseg(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path, maxseg=1)
    install.layouts["t0"] = {
        "full_tree_with_star": [
            ("tree_base", Segment(id=0, start=0, stop=130, rev=False, mi=False)),
            ("star_accent", Segment(id=1, start=80, stop=130, rev=False, mi=False, bm=3)),
        ]
    }

    with pytest.raises(ValueError, match="maxseg"):
        install.set_layout("full_tree_with_star")


async def test_set_layout_raises_when_maxseg_unknown_and_no_override(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path, maxseg=None)
    install.layouts["t0"] = {
        "tree_lower": [("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }

    with pytest.raises(ValueError, match="maxseg"):
        install.set_layout("tree_lower")


async def test_set_layout_uses_maxseg_override_when_firmware_lacks_it(fake_wled, tmp_path):
    ip = "10.0.3.90"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=130, buses=[{"pin": [16], "start": 0, "len": 130}], maxseg=None
    )
    install = await Installation.create(
        {"t0": {"ip": ip, "maxseg": 5}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await install.mark_bus_bounds("t0")
    assert install._ctrl["t0"].maxseg is None
    assert install._ctrl["t0"].maxseg_override == 5

    install.layouts["t0"] = {
        "whole_bus": [("whole_bus", Segment(id=0, start=0, stop=130, rev=False, mi=False))]
    }

    install.set_layout("whole_bus")  # doesn't raise -- override covers it

    assert install._ctrl["t0"].named_seg_index == {"whole_bus": 0}


async def test_set_layout_history_entry_captures_true_prior_segments_not_staged_target(
    fake_wled, tmp_path
):
    # set_layout() stages the TARGET geometry onto device.state.seg before
    # anything is pushed -- if the state_history entry sync() records right
    # before posting captured that staged target instead of what was
    # actually live beforehand, revert() would diff the post-push state
    # against itself and silently do nothing.
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    prior_start_stop = (device.state.seg[0].start, device.state.seg[0].stop)

    install.layouts["t0"] = {
        "tree_lower": [
            ("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
        ]
    }
    install.set_layout("tree_lower")
    await install.sync()

    prior_entry = device.state_history[0]
    prior_seg = {s["id"]: s for s in prior_entry["seg"]}
    assert (prior_seg[0]["start"], prior_seg[0]["stop"]) == prior_start_stop


async def test_set_layout_rolls_back_local_state_on_sync_failure(fake_wled, tmp_path):
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    original_named_seg_index = dict(device.named_seg_index)
    original_seg_ids = sorted(s.id for s in device.state.seg)
    original_n_seg = device.n_seg

    install.layouts["t0"] = {
        "tree_lower": [
            ("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
        ]
    }
    install.set_layout("tree_lower")
    assert device.named_seg_index == {"tree_lower": 0}  # staged optimistically
    assert install.seg_idx["tree_lower"] == {"cidx": 0, "sidx": 0}

    fake_wled._blobs[device.ip]["_fail_with"] = {
        "/json/state": RuntimeError("simulated device failure")
    }

    with pytest.raises(RuntimeError):
        await install.sync()

    # rolled all the way back -- the failed switch never happened, as far
    # as the local model is concerned.
    assert device.named_seg_index == original_named_seg_index
    assert sorted(s.id for s in device.state.seg) == original_seg_ids
    assert device.n_seg == original_n_seg
    assert install.seg_idx.get("tree_lower") is None


async def test_boundary_overlay_seg_kwd_collision_is_expected(fake_wled, tmp_path):
    # Documented, accepted tradeoff (2026-08-21): a bare seg_kwd query for
    # a region's name also matches that region's own overlay segment,
    # since matching is plain substring and the overlay's name necessarily
    # contains the region's name. A bare seg_kwd query still can't tell
    # them apart -- that's the pinned-down behavior below. Roadmap item 5
    # (tagging) is the actual fix: the generator auto-tags every overlay
    # segment "overlay", so seg_tags disambiguates precisely -- see the
    # second half of this test.
    install = await _tree_install(fake_wled, tmp_path)
    records = await install._generate_basic_layout_records("t0", overlay_bm=3)
    install.layouts["t0"] = {
        "boundary_overlay": [
            (name, Segment(id=sid, start=start, stop=stop, rev=False, mi=False, bm=bm), tags)
            if tags
            else (name, Segment(id=sid, start=start, stop=stop, rev=False, mi=False, bm=bm))
            for name, sid, start, stop, bm, tags in records["boundary_overlay"]
        ]
    }

    install.set_layout("boundary_overlay")

    matched = install._resolve_by_kwd("trunk")
    device = install._ctrl["t0"]
    cidx = install.ctrl.index(device)
    matched_names = {
        name
        for name, idx in install.seg_idx.items()
        if idx["cidx"] == cidx and idx["sidx"] in matched[cidx]
    }
    assert matched_names == {"t0_s0_trunk", "t0_s0_trunk_overlay"}

    # Now the actual roadmap-item-5 fix: seg_tags=["overlay"] disambiguates
    # precisely where seg_kwd alone can't.
    assert install.tags_for("t0_s0_trunk_overlay") == {"overlay"}
    assert install.tags_for("t0_s0_trunk") == {"primary"}

    only_overlay = install._resolve_selector(seg_kwd="trunk", seg_tags=["overlay"])
    only_overlay_names = {
        name
        for name, idx in install.seg_idx.items()
        if idx["cidx"] == cidx and idx["sidx"] in only_overlay.get(cidx, [])
    }
    assert only_overlay_names == {"t0_s0_trunk_overlay"}


# --- maxseg-aware layout filtering + set_layout(ctrl_name) ------------------
#
# 2026-08-21 (round 3): a generated/registered layout that can't physically
# fit a controller's maxseg is useless -- print_basic_layouts()/
# print_installation_basic_layouts() now drop an oversized pattern before
# printing (warned, not silent), and create() applies the same filter to a
# CFG's registered layouts, so an oversized layout never becomes selectable
# via set_layout() in the first place. set_layout() also grew an optional
# ctrl_name (default None preserves the original "every controller that has
# this layout" behavior) so an asymmetric Installation -- where the same
# layout name doesn't necessarily fit/exist on every controller -- can stage
# a different layout per controller in one chain before a single sync().
# That in turn means one sync() call can now cover multiple controllers each
# independently staged/rolled-back, which is exactly what motivated fixing
# sync()'s gather() race (see sync()'s docstring): a bare try/finally around
# a default asyncio.gather() could rebuild seg_idx before every controller's
# update() had actually finished rolling back or committing.

async def _two_ctrl_install(fake_wled, tmp_path, maxseg0: int | None = 32, maxseg1: int | None = 32):
    ip0, ip1 = "10.0.4.50", "10.0.4.51"
    fake_wled._blobs[ip0] = make_json_blob(
        ip0, n_seg=1, seg_len=130, buses=[{"pin": [16], "start": 0, "len": 130}], maxseg=maxseg0
    )
    fake_wled._blobs[ip1] = make_json_blob(
        ip1, n_seg=1, seg_len=130, buses=[{"pin": [17], "start": 0, "len": 130}], maxseg=maxseg1
    )
    return await Installation.create(
        {"t0": {"ip": ip0}, "t1": {"ip": ip1}},
        boundary_store_path=tmp_path / "boundaries.json",
    )


async def _two_tree_install(fake_wled, tmp_path, maxseg0: int | None = 32, maxseg1: int | None = 32):
    install = await _two_ctrl_install(fake_wled, tmp_path, maxseg0, maxseg1)
    for ctr in ("t0", "t1"):
        await install.mark_bus_bounds(ctr)
        await install.mark_boundary(ctr, "trunk_end", 39)
        await install.mark_boundary(ctr, "mid_branch_start", 40)
        await install.mark_boundary(ctr, "mid_branch_end", 79)
        await install.mark_boundary(ctr, "upper_branch_start", 80)
    return install


async def test_print_basic_layouts_drops_oversized_pattern_with_warning(fake_wled, tmp_path):
    # The single-bus tree fixture's boundary_overlay pattern is 6 segments
    # (see test_generate_basic_layout_records_single_bus_all_five_patterns);
    # maxseg=5 is exactly one below that, so only boundary_overlay should be
    # dropped -- every other (smaller) pattern still fits and stays.
    install = await _tree_install(fake_wled, tmp_path, maxseg=5)

    with pytest.warns(RuntimeWarning, match="boundary_overlay"):
        result = await install.print_basic_layouts("t0", overlay_bm=3)

    assert '"boundary_overlay":' not in result
    for key in ("string", "boundary", "string_overlay", "boundary_string_overlay"):
        assert f'"{key}":' in result


async def test_print_basic_layouts_keeps_everything_when_maxseg_unknown(fake_wled, tmp_path):
    # No maxseg override configured and the fake firmware doesn't expose
    # info.leds.maxseg -- there's nothing to validate against, so nothing
    # should be dropped (matches _drop_oversized_layouts()'s documented
    # "skip filtering, keep everything" behavior when maxseg is unknowable).
    install = await _tree_install(fake_wled, tmp_path, maxseg=None)

    result = await install.print_basic_layouts("t0", overlay_bm=3)

    for key in ("string", "boundary", "string_overlay", "boundary_string_overlay", "boundary_overlay"):
        assert f'"{key}":' in result


async def test_print_installation_basic_layouts_drops_oversized_pattern_per_controller(
    fake_wled, tmp_path
):
    # t0's maxseg (5) is too small for boundary_overlay (6 segments); t1's
    # (32) isn't -- the filter is applied independently per controller, so
    # the same pattern should be dropped from one block and kept in the
    # other within the same printed CFG.
    install = await _two_tree_install(fake_wled, tmp_path, maxseg0=5, maxseg1=32)

    with pytest.warns(RuntimeWarning, match="boundary_overlay"):
        result = await install.print_installation_basic_layouts(overlay_bm=3)

    t0_block, _, t1_block = result.partition('"t1": {')
    assert '"boundary_overlay":' not in t0_block
    assert '"boundary_overlay":' in t1_block


async def test_create_drops_oversized_layout_from_cfg_with_warning(fake_wled):
    ip = "10.0.3.170"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130, maxseg=5)
    small_layout = [("small", Segment(id=0, start=0, stop=130, rev=False, mi=False))]
    big_layout = [
        (f"seg_{i}", Segment(id=i, start=i * 10, stop=(i + 1) * 10, rev=False, mi=False))
        for i in range(6)
    ]
    conf = {
        "t0": {"ip": ip, "named_segments": {"small": small_layout, "big": big_layout}}
    }

    with pytest.warns(RuntimeWarning, match="big"):
        install = await Installation.create(conf)

    assert install.layouts["t0"] == {"small": small_layout}
    assert "big" not in install.layouts["t0"]

    with pytest.raises(ValueError, match="no layout named"):
        install.set_layout("big", "t0")


async def test_set_layout_ctrl_name_restricts_to_one_controller(fake_wled, tmp_path):
    install = await _two_ctrl_install(fake_wled, tmp_path)
    install.layouts["t0"] = {
        "lower": [("t0_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }
    install.layouts["t1"] = {
        "lower": [("t1_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }
    device0 = install._ctrl["t0"]
    device1 = install._ctrl["t1"]
    t1_seg_before = list(device1.state.seg)
    t1_named_before = dict(device1.named_seg_index)

    result = install.set_layout("lower", "t0")

    assert result is install
    assert device0.named_seg_index == {"t0_lower": 0}
    assert install.seg_idx["t0_lower"] == {"cidx": 0, "sidx": 0}
    # t1 -- not named -- is completely untouched
    assert device1.state.seg == t1_seg_before
    assert device1.named_seg_index == t1_named_before
    assert "t1_lower" not in install.seg_idx


async def test_set_layout_ctrl_name_unknown_controller_raises_keyerror(fake_wled, tmp_path):
    install = await _two_ctrl_install(fake_wled, tmp_path)
    install.layouts["t0"] = {
        "lower": [("t0_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }

    with pytest.raises(KeyError):
        install.set_layout("lower", "not_a_controller")


async def test_set_layout_ctrl_name_missing_layout_raises_valueerror(fake_wled, tmp_path):
    install = await _two_ctrl_install(fake_wled, tmp_path)
    install.layouts["t0"] = {
        "lower": [("t0_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }
    # "t1" has no layouts registered at all -- explicitly asking for it on
    # t1 should raise rather than silently doing nothing, unlike the
    # default ctrl_name=None's per-controller skip.

    with pytest.raises(ValueError, match="lower"):
        install.set_layout("lower", "t1")


async def test_set_layout_chained_different_layouts_per_controller_single_sync(
    fake_wled, tmp_path
):
    install = await _two_ctrl_install(fake_wled, tmp_path)
    install.layouts["t0"] = {
        "layout_a": [("t0_a", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }
    install.layouts["t1"] = {
        "layout_b": [("t1_b", Segment(id=0, start=0, stop=60, rev=False, mi=False))]
    }
    device0, device1 = install._ctrl["t0"], install._ctrl["t1"]
    posts0, posts1 = [], []
    orig0, orig1 = device0.post_state, device1.post_state

    async def spy0(data=None):
        posts0.append(data)
        return await orig0(data=data)

    async def spy1(data=None):
        posts1.append(data)
        return await orig1(data=data)

    device0.post_state, device1.post_state = spy0, spy1

    await install.set_layout("layout_a", "t0").set_layout("layout_b", "t1").sync()

    assert len(posts0) == 1  # one round trip per controller
    assert len(posts1) == 1
    assert device0.named_seg_index == {"t0_a": 0}
    assert device1.named_seg_index == {"t1_b": 0}
    assert (device0.state._seg_map[0].start, device0.state._seg_map[0].stop) == (0, 80)
    assert (device1.state._seg_map[0].start, device1.state._seg_map[0].stop) == (0, 60)
    assert install.seg_idx["t0_a"] == {"cidx": 0, "sidx": 0}
    assert install.seg_idx["t1_b"] == {"cidx": 1, "sidx": 0}


async def test_sync_partial_failure_rolls_back_only_failing_controller(fake_wled, tmp_path):
    # The core regression test for sync()'s gather() race: two controllers
    # each independently staged via set_layout(name, ctrl_name), one push
    # fails and one succeeds in the same sync() call -- seg_idx must end up
    # correct for BOTH outcomes, not just whichever controller's update()
    # coroutine happened to finish first.
    install = await _two_ctrl_install(fake_wled, tmp_path)
    device0, device1 = install._ctrl["t0"], install._ctrl["t1"]
    original_named0 = dict(device0.named_seg_index)
    original_ids0 = sorted(s.id for s in device0.state.seg)
    original_n_seg0 = device0.n_seg

    install.layouts["t0"] = {
        "lower": [("t0_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }
    install.layouts["t1"] = {
        "lower": [("t1_lower", Segment(id=0, start=0, stop=60, rev=False, mi=False))]
    }
    install.set_layout("lower", "t0").set_layout("lower", "t1")
    assert install.seg_idx["t0_lower"] == {"cidx": 0, "sidx": 0}
    assert install.seg_idx["t1_lower"] == {"cidx": 1, "sidx": 0}

    # only t0's push fails; t1's succeeds
    fake_wled._blobs[device0.ip]["_fail_with"] = {
        "/json/state": RuntimeError("simulated t0 failure")
    }

    with pytest.raises(RuntimeError):
        await install.sync()

    # t0 rolled all the way back to its pre-set_layout() state
    assert device0.named_seg_index == original_named0
    assert sorted(s.id for s in device0.state.seg) == original_ids0
    assert device0.n_seg == original_n_seg0
    # t1's switch genuinely succeeded and is unaffected by t0's failure
    assert device1.named_seg_index == {"t1_lower": 0}

    # seg_idx reflects both outcomes correctly, regardless of which
    # controller's update() coroutine happened to finish first
    assert install.seg_idx.get("t0_lower") is None
    assert install.seg_idx["t1_lower"] == {"cidx": 1, "sidx": 0}


async def test_sync_multiple_controller_failures_raises_first_and_warns_about_rest(
    fake_wled, tmp_path
):
    install = await _two_ctrl_install(fake_wled, tmp_path)
    device0, device1 = install._ctrl["t0"], install._ctrl["t1"]
    install.layouts["t0"] = {
        "lower": [("t0_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }
    install.layouts["t1"] = {
        "lower": [("t1_lower", Segment(id=0, start=0, stop=60, rev=False, mi=False))]
    }
    install.set_layout("lower", "t0").set_layout("lower", "t1")

    fake_wled._blobs[device0.ip]["_fail_with"] = {
        "/json/state": RuntimeError("device0 failure")
    }
    fake_wled._blobs[device1.ip]["_fail_with"] = {
        "/json/state": ValueError("device1 failure")
    }

    with pytest.warns(RuntimeWarning, match="2 controllers failed"):
        with pytest.raises(RuntimeError, match="device0 failure"):
            await install.sync()

    # both still rolled back correctly, even though only the first
    # (t0's) exception was the one actually raised
    assert device0.named_seg_index == {}
    assert device1.named_seg_index == {}
    assert install.seg_idx.get("t0_lower") is None
    assert install.seg_idx.get("t1_lower") is None


# --- roadmap item 5: segment tagging ----------------------------------------
#
# Tags are a wled_control-only bookkeeping concept -- never part of a
# Segment's wire format, never sent to WLED. Declared either via an optional
# 3rd element on a named_segments entry (CFG-declarative, mirrors how
# geometry itself is already declared), or added at runtime via
# Installation.tag()/untag(). Installation.seg_tags (name -> tags) and
# Installation.tag_idx (tag -> names) are rebuilt by _rebuild_seg_idx()
# alongside seg_idx itself -- see that method's docstring for the prune/
# merge rules that let runtime-added tags survive an unrelated sync() while
# still clearing out a name a layout switch retired.

TAGGED_INSTALL = {
    "c0": {
        "ip": "10.0.0.20",
        "named_segments": {
            "main": [
                ("post_left", Segment(id=0, start=0, stop=50, rev=False, mi=False)),
                (
                    "eave_north_overlay",
                    Segment(id=1, start=50, stop=100, rev=False, mi=False, bm=3),
                    {"overlay"},
                ),
            ],
        },
    },
}


async def test_named_segments_cfg_can_declare_tags(fake_wled):
    install = await create_installation(TAGGED_INSTALL)
    assert install.tags_for("eave_north_overlay") == {"overlay"}
    assert install.tags_for("post_left") == set()
    assert install.names_with_tag("overlay") == {"eave_north_overlay"}
    assert install.names_with_tag("nonexistent") == set()


async def test_tag_and_untag_at_runtime(fake_wled):
    install = await create_installation(FAKE_INSTALL)

    install.tag("post_left", "porch", "left")
    assert install.tags_for("post_left") == {"porch", "left"}
    assert install.names_with_tag("porch") == {"post_left"}

    install.untag("post_left", "left")
    assert install.tags_for("post_left") == {"porch"}
    assert install.names_with_tag("left") == set()

    install.untag("post_left")  # no args -> remove everything
    assert install.tags_for("post_left") == set()
    assert install.names_with_tag("porch") == set()


async def test_tag_raises_on_unknown_segment_name(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    with pytest.raises(KeyError):
        install.tag("does_not_exist", "x")
    with pytest.raises(KeyError):
        install.untag("does_not_exist")


async def test_runtime_tag_survives_a_sync_that_does_not_touch_layouts(fake_wled):
    # _rebuild_seg_idx() runs after every sync(), whether or not that sync
    # touched layouts at all -- a runtime tag must not get wiped just
    # because *something else* was synced.
    install = await create_installation(FAKE_INSTALL)
    install.tag("post_left", "porch")

    await install.seg(seg_kwd="post_left", bri=100).sync()

    assert install.tags_for("post_left") == {"porch"}


async def test_tags_are_dropped_when_a_layout_switch_retires_the_name(
    fake_wled, tmp_path
):
    install = await _tree_install(fake_wled, tmp_path)
    install.layouts["t0"] = {
        "a": [("only_in_a", Segment(id=0, start=0, stop=10, rev=False, mi=False))],
        "b": [("only_in_b", Segment(id=0, start=0, stop=10, rev=False, mi=False))],
    }
    install.set_layout("a")
    install.tag("only_in_a", "temp")
    assert install.tags_for("only_in_a") == {"temp"}

    install.set_layout("b")  # only_in_a is no longer a live name

    assert install.tags_for("only_in_a") == set()
    assert install.names_with_tag("temp") == set()
    assert "only_in_a" not in install.seg_tags


async def test_seg_tags_any_vs_all_mode(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    install.tag("post_left", "a", "b")
    install.tag("eave_north", "a")

    any_match = install._resolve_selector(seg_tags=["a", "b"], tag_mode="any")
    all_match = install._resolve_selector(seg_tags=["a", "b"], tag_mode="all")

    def _names(resolved):
        return {
            name
            for name, idx in install.seg_idx.items()
            if idx["cidx"] in resolved and idx["sidx"] in resolved[idx["cidx"]]
        }

    assert _names(any_match) == {"post_left", "eave_north"}
    assert _names(all_match) == {"post_left"}

    with pytest.raises(ValueError):
        install._resolve_selector(seg_tags=["a"], tag_mode="nonsense")


async def test_seg_kwd_and_seg_tags_combine_with_and(fake_wled):
    install = await create_installation(TAGGED_INSTALL)

    # seg_kwd alone matches both eave_north_overlay (substring "north") --
    # only one candidate here, so add a second "north"-bearing segment to
    # actually exercise the AND-narrowing.
    install.tag("post_left", "north")  # deliberately not name-matching "north"

    install.seg(seg_kwd="north", seg_tags=["overlay"], fx=9)

    device = install._ctrl["c0"]
    touched = [s.tocommand() for s in device.state.seg if s.tocommand()]
    assert len(touched) == 1
    assert touched[0]["id"] == 1  # eave_north_overlay, not post_left
    assert touched[0]["fx"] == 9


async def test_where_tags_boolean_query(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    install.tag("post_left", "trunk", "even")
    install.tag("eave_north", "branch", "even")

    def _names(resolved):
        return {
            name
            for name, idx in install.seg_idx.items()
            if idx["cidx"] in resolved and idx["sidx"] in resolved[idx["cidx"]]
        }

    or_match = install._resolve_selector(where_tags="trunk | branch")
    assert _names(or_match) == {"post_left", "eave_north"}

    and_match = install._resolve_selector(where_tags="trunk & even")
    assert _names(and_match) == {"post_left"}

    not_match = install._resolve_selector(where_tags="!trunk")
    assert "post_left" not in _names(not_match)

    grouped = install._resolve_selector(where_tags="(trunk | branch) & even")
    assert _names(grouped) == {"post_left", "eave_north"}


async def test_where_tags_is_a_strict_superset_of_seg_tags_any_all(fake_wled):
    # where_tags="a | b" / "a & b" should agree exactly with
    # seg_tags=["a","b"], tag_mode="any"/"all" on the same tag set.
    install = await create_installation(FAKE_INSTALL)
    install.tag("post_left", "a", "b")
    install.tag("eave_north", "a")

    any_via_seg_tags = install._resolve_selector(seg_tags=["a", "b"], tag_mode="any")
    any_via_where = install._resolve_selector(where_tags="a | b")
    all_via_seg_tags = install._resolve_selector(seg_tags=["a", "b"], tag_mode="all")
    all_via_where = install._resolve_selector(where_tags="a & b")

    assert any_via_seg_tags == any_via_where
    assert all_via_seg_tags == all_via_where


async def test_where_tags_combines_with_seg_kwd_via_and(fake_wled):
    install = await create_installation(TAGGED_INSTALL)
    install.tag("post_left", "north")  # name doesn't contain "north"

    install.seg(seg_kwd="north", where_tags="overlay", fx=9)

    device = install._ctrl["c0"]
    touched = [s.tocommand() for s in device.state.seg if s.tocommand()]
    assert len(touched) == 1
    assert touched[0]["id"] == 1  # eave_north_overlay, not post_left


async def test_where_tags_raises_tag_query_syntax_error_on_bad_expression(fake_wled):
    install = await create_installation(FAKE_INSTALL)
    with pytest.raises(TagQuerySyntaxError):
        install._resolve_selector(where_tags="trunk &")


async def test_exclude_kwd_removes_matching_names(fake_wled):
    install = await create_installation(TAGGED_INSTALL)

    idx = install._resolve_selector(seg_kwd="eave", exclude_kwd="overlay")

    def _names(resolved):
        return {
            name
            for name, i in install.seg_idx.items()
            if i["cidx"] in resolved and i["sidx"] in resolved[i["cidx"]]
        }

    assert _names(idx) == set()  # the only "eave" segment is the overlay one

    idx_all_but_overlay = install._resolve_selector(exclude_kwd="overlay")
    assert _names(idx_all_but_overlay) == {"post_left"}


async def test_seg_kwd_accepts_a_list_matching_any_substring(fake_wled):
    install = await create_installation(FAKE_INSTALL)

    idx = install._resolve_selector(seg_kwd=["post", "north"])

    def _names(resolved):
        return {
            name
            for name, i in install.seg_idx.items()
            if i["cidx"] in resolved and i["sidx"] in resolved[i["cidx"]]
        }

    assert _names(idx) == {"post_left", "eave_north"}
    # a bare string still behaves exactly as before
    assert install._resolve_selector(seg_kwd="post") == install._resolve_selector(
        seg_kwd=["post"]
    )


async def test_basic_layout_boundary_overlay_auto_tags_overlay_segments(
    fake_wled, tmp_path
):
    install = await _tree_install(fake_wled, tmp_path)
    records = await install._generate_basic_layout_records("t0", overlay_bm=3)

    tags_by_name = {name: tags for name, sid, start, stop, bm, tags in records["boundary_overlay"]}
    assert tags_by_name["t0_s0_trunk"] == {"primary"}
    assert tags_by_name["t0_s0_trunk_overlay"] == {"overlay"}
    assert tags_by_name["t0_s0_mid_branch_overlay"] == {"overlay"}
    assert tags_by_name["t0_s0_upper_branch_overlay"] == {"overlay"}


async def test_format_segment_record_renders_tags_as_third_tuple_element(fake_wled):
    # A bare name with no explicit tags still gets its own stem auto-tag
    # (roadmap item 5, expanded) -- there's no longer a true "no tags" case.
    line_no_explicit_tags = Installation._format_segment_record("n", 0, 0, 10)
    line_with_tags = Installation._format_segment_record("n", 0, 0, 10, bm=2, tags={"overlay"})

    assert line_no_explicit_tags == (
        '("n", Segment(id=0, start=0, stop=10, rev=False, mi=False, bm=0), {\'n\'})'
    )
    assert line_with_tags == (
        '("n", Segment(id=0, start=0, stop=10, rev=False, mi=False, bm=2), {\'n\', \'overlay\'})'
    )


# --- _stem_tags() / print_cfg_with_rebuilt_tags() -- expanded auto-tagging -

def test_stem_tags_splits_name_and_derives_parity():
    # The user's own motivating example: "t0_s2_upper_branch" -> every
    # underscore-separated stem as a tag, plus "even" derived from "s2"'s
    # (and "t0"'s) trailing digit being even.
    assert Installation._stem_tags("t0_s2_upper_branch") == {
        "t0", "s2", "upper", "branch", "even",
    }


def test_stem_tags_odd_index_stem():
    assert "odd" in Installation._stem_tags("s1_trunk")
    assert "even" not in Installation._stem_tags("s1_trunk")


def test_stem_tags_controller_stem_does_not_contribute_parity():
    # "h1"/"t1" look index-shaped but are controller/house names, not a
    # string index -- they must not inject a parity tag onto every single
    # segment on that controller.
    tags = Installation._stem_tags("h1_trunk")
    assert "h1" in tags
    assert "odd" not in tags
    assert "even" not in tags


def test_stem_tags_controller_digit_does_not_override_string_index_parity():
    # "t1" (odd-looking) and "s2" (even) used to "disagree" and leave both
    # parity tags present; only "s2" determines parity now.
    tags = Installation._stem_tags("t1_s2_trunk")
    assert "even" in tags
    assert "odd" not in tags


def test_stem_tags_ignores_non_index_shaped_stems():
    # A plain word stem contributes itself but no parity tag.
    assert Installation._stem_tags("upper") == {"upper"}


def test_format_segment_record_merges_stem_tags_with_explicit_tags():
    line = Installation._format_segment_record(
        "t0_s0_trunk", 0, 0, 40, bm=0, tags={"primary"}
    )
    assert line == (
        '("t0_s0_trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False, bm=0), '
        "{'even', 'primary', 's0', 't0', 'trunk'})"
    )


def test_print_cfg_with_rebuilt_tags_adds_stem_tags_keeping_explicit_ones():
    cfg = {
        "t0": {
            "ip": "192.0.2.151",
            "named_segments": {
                "boundary": [
                    (
                        "t0_s2_upper_branch",
                        Segment(id=8, start=340, stop=390, rev=False, mi=False, bm=0),
                        {"primary", "branch"},
                    ),
                ],
            },
            "maxseg": 32,
        },
    }

    result = Installation.print_cfg_with_rebuilt_tags(cfg)

    assert result == (
        "CFG = {\n"
        '    "t0": {\n'
        '        "ip": "192.0.2.151",\n'
        '        "named_segments": {\n'
        '            "boundary": [\n'
        '                ("t0_s2_upper_branch", Segment(id=8, start=340, stop=390, '
        "rev=False, mi=False, bm=0), {'branch', 'even', 'primary', 's2', 't0', "
        "'upper'}),\n"
        "            ],\n"
        "        },\n"
        '        "maxseg": 32,\n'
        "    },\n"
        "}"
    )


def test_print_cfg_with_rebuilt_tags_converts_list_form_to_one_layout():
    """The migration path for a pre-removal list-form CFG: its entries come
    back out as a single named layout, other keys passed through."""
    cfg = {
        "t0": {
            "ip": "1.2.3.4",
            "named_segments": [
                ("t0_s0_trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False)),
                ("t0_s1_trunk", Segment(id=1, start=40, stop=80, rev=False, mi=False)),
            ],
            "uniform_len_segs": True,
        },
    }

    result = Installation.print_cfg_with_rebuilt_tags(cfg, list_layout_name="strings")

    assert '"named_segments": {' in result
    assert '"strings": [' in result
    assert '"named_segments": [' not in result
    scope = {"Segment": Segment}
    exec(result, scope)
    converted = scope["CFG"]["t0"]["named_segments"]
    assert list(converted) == ["strings"]
    assert [e[0] for e in converted["strings"]] == ["t0_s0_trunk", "t0_s1_trunk"]
    assert scope["CFG"]["t0"]["uniform_len_segs"] is True  # passed through


def test_print_cfg_with_rebuilt_tags_preserves_every_entry_field():
    """Re-rendering tags must not change geometry or structure: rev/mi
    values and fields the generators never emit (grp/of/...) survive."""
    cfg = {
        "t0": {
            "ip": "1.2.3.4",
            "named_segments": {
                "odd": [
                    (
                        "t0_s0_trunk",
                        Segment(id=0, start=0, stop=40, rev=True, mi=True, grp=2, spc=1, of=5, bm=3),
                    ),
                ],
            },
        },
    }

    result = Installation.print_cfg_with_rebuilt_tags(cfg)

    scope = {"Segment": Segment}
    exec(result, scope)
    [(_name, seg, _tags)] = scope["CFG"]["t0"]["named_segments"]["odd"]
    assert (seg.rev, seg.mi, seg.grp, seg.spc, seg.of, seg.bm) == (True, True, 2, 1, 5, 3)


def test_print_cfg_with_rebuilt_tags_accepts_bare_two_tuples():
    cfg = {
        "t0": {
            "ip": "1.2.3.4",
            "named_segments": {
                "main": [
                    ("t0_s0_trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False)),
                ],
            },
        },
    }

    result = Installation.print_cfg_with_rebuilt_tags(cfg)

    assert "{'even', 's0', 't0', 'trunk'}" in result


def test_print_cfg_with_rebuilt_tags_handles_multi_layout_dict_shape():
    cfg = {
        "t0": {
            "ip": "1.2.3.4",
            "named_segments": {
                "boundary": [
                    ("t0_s0_trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False, bm=0), {"primary"}),
                ],
                "string": [
                    ("t0_s0_string", Segment(id=0, start=0, stop=130, rev=False, mi=False, bm=0), {"primary"}),
                ],
            },
        },
    }

    result = Installation.print_cfg_with_rebuilt_tags(cfg)

    assert '"named_segments": {' in result
    assert '"boundary": [' in result
    assert '"string": [' in result
    assert "{'even', 'primary', 's0', 't0', 'trunk'}" in result
    assert "{'even', 'primary', 's0', 'string', 't0'}" in result


async def test_set_layout_resets_structural_fields_a_previous_look_left_behind(fake_wled, tmp_path):
    # roadmap item 14 Phase 0: a grouping/spacing/offset/blend mode left on a
    # reused id by a previous look used to survive a layout switch, because
    # set_layout() only ever sent start/stop/rev/mi (+bm when set).
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    await device.post_state({"seg": [{"id": 0, "grp": 3, "spc": 2, "of": 9, "bm": 5}]})
    assert device.state._seg_map[0].grp == 3

    install.layouts["t0"] = {
        "tree_lower": [("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }
    await install.set_layout("tree_lower").sync()

    seg = device.state._seg_map[0]
    assert (seg.grp, seg.spc, seg.of, seg.bm) == (1, 0, 0, 0)


async def test_set_layout_chained_seg_overrides_structural_default(fake_wled, tmp_path):
    # anything chained after set_layout() mutates the same staged segments,
    # so it still wins over the structural defaults -- e.g. an offset.
    install = await _tree_install(fake_wled, tmp_path)
    device = install._ctrl["t0"]
    install.layouts["t0"] = {
        "tree_lower": [("tree_lower", Segment(id=0, start=0, stop=80, rev=False, mi=False))]
    }

    await install.set_layout("tree_lower").seg(seg_kwd="tree_lower", of=12).sync()

    assert device.state._seg_map[0].of == 12


# --- roadmap item 14: layout_drift() (structured segment diff, first consumer) ---

DRIFT_CFG = {
    "c0": {
        "ip": "10.0.1.10",
        "named_segments": {
            "halves": [
                ("left", Segment(id=0, start=0, stop=50)),
                ("right", Segment(id=1, start=50, stop=100, rev=True)),
            ],
            "whole": [("all", Segment(id=0, start=0, stop=100))],
        },
    },
    "c1": {
        "ip": "10.0.1.11",
        "named_segments": {"whole": [("c1_all", Segment(id=0, start=0, stop=260))]},
    },
}


async def test_layout_drift_matches_right_after_set_layout(fake_wled):
    install = await Installation.create(DRIFT_CFG)
    await install.set_layout("halves", "c0").set_layout("whole", "c1").sync()

    reports = await install.layout_drift()

    assert reports["c0"].layout_name == "halves" and reports["c0"].source == "active"
    assert reports["c0"].matches, reports["c0"].summary()
    assert reports["c1"].matches, reports["c1"].summary()
    assert install.c0.active_layout == "halves" and install.c1.active_layout == "whole"


async def test_layout_drift_reports_device_side_edits(fake_wled):
    install = await Installation.create(DRIFT_CFG)
    await install.set_layout("halves", "c0").sync()
    live = fake_wled._blobs["10.0.1.10"]["state"]["seg"]
    live[1]["rev"] = False          # someone flipped it in the WLED app
    live[0]["n"] = "porch"          # ...and renamed a segment
    live[1]["fx"] = 2               # appearance is never part of a layout

    report = (await install.layout_drift("c0"))["c0"]

    assert not report.matches
    assert report.segments["right"]["rev"].verdict is Verdict.DRIFT
    assert report.segments["left"]["n"].b == "porch"
    assert "fx" not in report.segments["right"]
    assert {(n, r.field) for n, r in report.drift} == {("left", "n"), ("right", "rev")}
    assert "DRIFT" in report.summary() and "CFG name wins" in report.summary()


async def test_layout_drift_infers_layout_when_nothing_is_recorded(fake_wled, tmp_path):
    first = await Installation.create(DRIFT_CFG)
    await first.set_layout("halves", "c0").sync()

    # new session with no device facts recorded (a different, empty store)
    fresh = await Installation.create(DRIFT_CFG, device_state_path=tmp_path / "none.json")
    assert fresh.c0.active_layout is None and fresh.c0.applied_layout is None
    report = (await fresh.layout_drift("c0"))["c0"]

    assert report.source == "inferred" and report.layout_name == "halves"
    assert report.matches
    assert [c[0] for c in report.candidates] == ["halves", "whole"]
    assert report.candidates[0][1] == 0  # no geometry mismatches


async def test_layout_drift_unmatched_and_extra_segments(fake_wled):
    install = await Installation.create(DRIFT_CFG)  # live: fake default 2 x 130px
    report = (await install.layout_drift("c0"))["c0"]
    assert report.source == "unmatched" and report.layout_name is None
    assert not report.matches and report.candidates

    explicit = (await install.layout_drift("c0", "whole"))["c0"]
    assert explicit.source == "explicit"
    assert explicit.segments["all"]["stop"].verdict is Verdict.DRIFT
    assert [s.id for s in explicit.extra] == [1]
    assert "set_layout() would delete" in explicit.summary()


async def test_layout_drift_is_read_only_and_keeps_a_staged_layout(fake_wled):
    install = await Installation.create(DRIFT_CFG)
    await install.set_layout("halves", "c0").sync()
    device = install.c0
    install.set_layout("whole", "c0")  # staged, not synced
    staged = [s.todict() for s in device.state.seg]
    posts_before = len(device.post_history)

    report = (await install.layout_drift("c0"))["c0"]

    assert report.layout_name == "halves" and report.source == "active"  # what's live
    assert report.matches
    assert any("staged but not synced" in n for n in report.notes)
    assert [s.todict() for s in device.state.seg] == staged  # local model untouched
    assert len(device.post_history) == posts_before  # nothing pushed
    await install.sync()
    assert device.active_layout == "whole"


async def test_layout_drift_unreachable_controller_gets_error_report(fake_wled):
    from wled import WLEDConnectionError

    install = await Installation.create(DRIFT_CFG)
    fake_wled._blobs["10.0.1.11"]["_fail_with"] = {"/json": WLEDConnectionError("gone")}

    reports = await install.layout_drift()

    assert isinstance(reports["c1"].error, WLEDConnectionError)
    assert "could not fetch" in reports["c1"].summary()
    assert reports["c0"].error is None


async def test_layout_drift_argument_validation(fake_wled):
    install = await Installation.create(DRIFT_CFG)
    with pytest.raises(KeyError):
        await install.layout_drift("nope")
    with pytest.raises(ValueError):
        await install.layout_drift("c1", "halves")
    # without ctrl_name, a controller lacking that layout just says so
    reports = await install.layout_drift(layout_name="halves")
    assert reports["c1"].layout_name is None and "no layout named" in reports["c1"].notes[0]


async def test_layout_drift_ambiguous_inference_is_noted(fake_wled, tmp_path):
    cfg = {"c0": {"ip": "10.0.1.12", "named_segments": {
        "a": [("x", Segment(id=0, start=0, stop=260))],
        "b": [("x", Segment(id=0, start=0, stop=260))],
    }}}
    install = await Installation.create(cfg)
    await install.set_layout("a").sync()
    fresh = await Installation.create(cfg, device_state_path=tmp_path / "none.json")
    report = (await fresh.layout_drift())["c0"]
    assert report.source == "inferred"
    assert any("ambiguous" in n for n in report.notes)


async def test_active_layout_rolls_back_on_failed_push(fake_wled):
    install = await Installation.create(DRIFT_CFG)
    await install.set_layout("halves", "c0").sync()
    install.set_layout("whole", "c0")
    assert install.c0.active_layout == "whole"  # staged optimistically
    fake_wled._blobs["10.0.1.10"]["_fail_with"] = {"/json/state": RuntimeError("boom")}
    with pytest.raises(RuntimeError):
        await install.sync()
    assert install.c0.active_layout == "halves"


async def test_print_layout_drift_prints_every_summary(fake_wled, capsys):
    install = await Installation.create(DRIFT_CFG)
    await install.set_layout("halves", "c0").sync()
    capsys.readouterr()
    reports = await install.print_layout_drift()
    out = capsys.readouterr().out
    assert "c0: layout 'halves' (active) -- matches" in out
    assert set(reports) == {"c0", "c1"}


# --- roadmap item 14 section B, batch A: device facts in layout_drift() ---------


def _drift_cfg(**overrides):
    """DRIFT_CFG with c0's layouts replaced/extended (a CFG edited between
    sessions)."""
    cfg = {"c0": dict(DRIFT_CFG["c0"]), "c1": DRIFT_CFG["c1"]}
    cfg["c0"]["named_segments"] = {**DRIFT_CFG["c0"]["named_segments"], **overrides}
    return cfg


async def test_layout_drift_uses_the_stored_layout_in_a_fresh_session(fake_wled):
    first = await Installation.create(DRIFT_CFG)
    await first.set_layout("halves", "c0").sync()

    fresh = await Installation.create(DRIFT_CFG)  # same (per-test) device_state.json
    report = (await fresh.layout_drift("c0"))["c0"]

    assert (report.layout_name, report.source, report.reference) == ("halves", "stored", "applied")
    assert report.matches and not report.device_drift and not report.cfg_edited
    assert report.applied_at == fresh.c0.applied_layout.at
    assert report.candidates == []  # no inference needed
    assert "c0: layout 'halves' (stored) -- matches" in report.summary()


async def test_stored_layout_resolves_what_inference_cannot(fake_wled):
    # two layouts with identical geometry: inference can only say "ambiguous";
    # the store knows which one was actually applied
    cfg = {"c0": {"ip": "10.0.1.12", "named_segments": {
        "a": [("x", Segment(id=0, start=0, stop=260))],
        "b": [("x", Segment(id=0, start=0, stop=260))],
    }}}
    install = await Installation.create(cfg)
    await install.set_layout("b").sync()
    fresh = await Installation.create(cfg)
    report = (await fresh.layout_drift())["c0"]
    assert (report.layout_name, report.source) == ("b", "stored")
    assert not any("ambiguous" in n for n in report.notes)


async def test_cfg_edited_since_applied_is_separate_from_device_drift(fake_wled):
    first = await Installation.create(DRIFT_CFG)
    await first.set_layout("halves", "c0").sync()

    edited = _drift_cfg(halves=[
        ("left", Segment(id=0, start=0, stop=50, grp=2)),      # grouping added
        ("right_side", Segment(id=1, start=50, stop=100, rev=True)),  # renamed
        ("tail", Segment(id=2, start=100, stop=260)),          # new entry
    ])
    fresh = await Installation.create(edited)
    report = (await fresh.layout_drift("c0"))["c0"]

    assert report.reference == "applied"
    assert not report.device_drift  # the device still holds exactly what was pushed
    assert report.cfg_edited and not report.matches
    assert {n: [(r.field, r.a, r.b) for r in recs] for n, recs in report.cfg_changes.items()} == {
        "left": [("grp", 1, 2)],
        "right_side": [("n", "right", "right_side")],
    }
    assert report.cfg_added == ["tail"] and report.cfg_removed == []
    summary = report.summary()
    assert "matches what was applied; CFG edited since applied" in summary
    assert "grp 1 -> 2" in summary and "added to the layout: ['tail']" in summary
    assert fresh.c0.post_history == []  # report only: nothing re-applied


async def test_device_drift_and_cfg_edit_reported_together(fake_wled):
    first = await Installation.create(DRIFT_CFG)
    await first.set_layout("halves", "c0").sync()
    live = fake_wled._blobs["10.0.1.10"]["state"]["seg"]
    live[0]["rev"] = True  # flipped in the WLED app

    edited = _drift_cfg(halves=[
        ("left", Segment(id=0, start=0, stop=50)),
        ("right", Segment(id=1, start=50, stop=100, rev=False)),  # CFG edit
    ])
    fresh = await Installation.create(edited)
    report = (await fresh.layout_drift("c0"))["c0"]

    # device drift is measured against what was applied, not the edited CFG:
    # "right" is still rev=True live == applied, so it isn't device drift
    assert [(n, r.field) for n, r in report.drift] == [("left", "rev")]
    assert [(n, [r.field for r in recs]) for n, recs in report.cfg_changes.items()] == [("right", ["rev"])]
    assert "DRIFT, and CFG edited since applied" in report.summary()


async def test_applied_layout_removed_from_cfg_is_reported_not_reapplied(fake_wled):
    first = await Installation.create(DRIFT_CFG)
    await first.set_layout("halves", "c0").sync()

    cfg = {"c0": {"ip": "10.0.1.10", "named_segments": {
        "whole": [("all", Segment(id=0, start=0, stop=100))],
    }}}
    fresh = await Installation.create(cfg)
    assert fresh.c0.active_layout == "halves"  # seeded anyway (report only)
    report = (await fresh.layout_drift("c0"))["c0"]

    assert (report.layout_name, report.source, report.reference) == ("halves", "stored", "applied")
    assert not report.layout_in_cfg and report.cfg_edited and not report.device_drift
    assert not report.matches
    assert "layout no longer in the CFG" in report.summary()
    assert any("no longer in the CFG" in n for n in report.notes)
    assert fresh.c0.post_history == []


async def test_stored_layout_whose_geometry_changed_outside_set_layout(fake_wled):
    first = await Installation.create(DRIFT_CFG)
    await first.set_layout("halves", "c0").sync()
    # e.g. a preset carrying segment geometry loaded from the WLED app
    fake_wled._blobs["10.0.1.10"]["state"]["seg"] = [
        {"id": 0, "start": 0, "stop": 100, "n": "all", "grp": 1, "spc": 0, "of": 0,
         "rev": False, "mi": False, "on": True, "fx": 0}
    ]
    fresh = await Installation.create(DRIFT_CFG)
    report = (await fresh.layout_drift("c0"))["c0"]
    assert report.source == "stored" and report.device_drift
    assert any("fits ['whole']" in n for n in report.notes)


async def test_explicit_other_layout_compares_against_the_cfg(fake_wled):
    install = await Installation.create(DRIFT_CFG)
    await install.set_layout("halves", "c0").sync()
    report = (await install.layout_drift("c0", "whole"))["c0"]
    assert (report.source, report.reference) == ("explicit", "cfg")
    assert any("last layout applied to this controller is 'halves'" in n for n in report.notes)
    # and naming the applied layout explicitly still splits the two questions
    same = (await install.layout_drift("c0", "halves"))["c0"]
    assert (same.source, same.reference, same.matches) == ("explicit", "applied", True)


async def test_overlay_bm_on_a_controller_that_does_not_report_bm_still_matches(fake_wled):
    # the fake, like pre-16 firmware, doesn't report bm: the INFO row is shown
    # but no longer keeps the layout from matching
    cfg = {"c0": {"ip": "10.0.1.13", "named_segments": {"ov": [
        ("base", Segment(id=0, start=0, stop=130)),
        ("glitter", Segment(id=1, start=0, stop=130, bm=3), {"overlay"}),
    ]}}}
    install = await Installation.create(cfg)
    await install.set_layout("ov").sync()
    for s in fake_wled._blobs["10.0.1.13"]["state"]["seg"]:
        s.pop("bm", None)

    report = (await install.layout_drift())["c0"]

    assert report.segments["glitter"]["bm"].verdict is Verdict.INFO
    assert report.matches
    assert "blend modes need WLED 16+" in report.summary()


async def test_staged_layout_does_not_change_the_applied_reference(fake_wled):
    install = await Installation.create(DRIFT_CFG)
    await install.set_layout("halves", "c0").sync()
    install.set_layout("whole", "c0")  # staged only
    assert install.c0.active_layout == "whole"
    assert install.c0.applied_layout.layout == "halves"
    report = (await install.layout_drift("c0"))["c0"]
    assert (report.layout_name, report.source, report.reference) == ("halves", "active", "applied")
    await install.sync()
    assert install.c0.applied_layout.layout == "whole"
