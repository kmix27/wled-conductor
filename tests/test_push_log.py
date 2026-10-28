import json

import pytest

from wled_conductor.installation import Installation
from wled_conductor.models import Segment
from wled_conductor.push_log import PushLog, PushRecord


# Two controllers, each with two layouts over the same 100 LEDs.
FAKE_INSTALL = {
    "c0": {
        "ip": "10.0.3.10",
        "named_segments": {
            "main": [
                ("c0_a", Segment(id=0, start=0, stop=50, rev=False, mi=False)),
                ("c0_b", Segment(id=1, start=50, stop=100, rev=False, mi=False)),
            ],
            "whole": [("c0_all", Segment(id=0, start=0, stop=100, rev=False, mi=False))],
        },
    },
    "c1": {
        "ip": "10.0.3.11",
        "named_segments": {
            "main": [
                ("c1_a", Segment(id=0, start=0, stop=50, rev=False, mi=False)),
                ("c1_b", Segment(id=1, start=50, stop=100, rev=False, mi=False)),
            ],
            "whole": [("c1_all", Segment(id=0, start=0, stop=100, rev=False, mi=False))],
        },
    },
}


@pytest.fixture
async def inst(fake_wled, tmp_path):
    install = await Installation.create(
        FAKE_INSTALL,
        synced_preset_store_path=tmp_path / "synced.json",
        push_log_dir=tmp_path / "push_log",
    )
    await install.set_layout("main").sync()
    return install


def _seg(inst, ctrl, seg_id):
    return inst._ctrl[ctrl].state._seg_map[seg_id]


# --- logging -----------------------------------------------------------------

async def test_sync_logs_command_and_full_state_per_controller(inst):
    await inst.seg(fx=9, pal=8, sx=40).sync()
    rec = inst.push_log()[-1]
    assert rec.kind == "sync"
    assert rec.layout == "main"
    assert rec.save is None
    assert set(rec.controllers) == {"c0", "c1"}
    c0 = rec.controllers["c0"]
    assert c0.key == inst.identity_by_ctrl["c0"].key
    assert c0.layout == "main"
    assert {s["fx"] for s in c0.command["seg"]} == {9}
    assert [s["id"] for s in c0.state["seg"]] == [0, 1]
    assert all(s["pal"] == 8 and s["sx"] == 40 for s in c0.state["seg"])


async def test_sync_with_nothing_queued_isnt_logged(inst):
    before = len(inst.push_log())
    await inst.sync()
    assert len(inst.push_log()) == before


async def test_sync_save_row_carries_the_preset(inst):
    await inst.seg(fx=9).sync_save("rainbow", id=(10, 20), prepend_layout=False)
    rec = inst.push_log()[-1]
    assert rec.kind == "sync_save"
    assert rec.save == {"id": 10, "name": "rainbow"}
    assert "'rainbow' -> 10" in str(rec)


async def test_revert_is_logged(inst):
    await inst.seg(bri=40).sync()
    await inst.revert()
    rec = inst.push_log()[-1]
    assert rec.kind == "revert"
    assert all(s["bri"] == 255 for s in rec.controllers["c0"].state["seg"])


async def test_push_log_is_oldest_first_and_numbered_from_the_newest(inst):
    for bri in (10, 20, 30):
        await inst.seg(bri=bri).sync()
    last = inst.push_log(last=2)
    assert [r.controllers["c0"].state["seg"][0]["bri"] for r in last] == [20, 30]
    lines = str(last).splitlines()
    assert lines[0].lstrip().startswith("-2")
    assert lines[1].lstrip().startswith("-1")


async def test_rows_land_in_a_daily_file_named_after_the_installation(fake_wled, tmp_path):
    inst = await Installation.create(FAKE_INSTALL, push_log_dir=tmp_path / "log")
    await inst.seg(bri=10).sync()
    files = list((tmp_path / "log" / "unnamed").glob("*.jsonl"))
    assert len(files) == 1
    row = json.loads(files[0].read_text().splitlines()[-1])
    assert row["schema"] == 1


async def test_a_failed_log_write_warns_and_the_push_stands(inst, monkeypatch):
    def broken(self, record):
        raise OSError("disk full")

    monkeypatch.setattr(PushLog, "append", broken)
    with pytest.warns(RuntimeWarning, match="logging it .* failed"):
        await inst.seg(bri=10).sync()
    assert _seg(inst, "c0", 0).bri == 10


async def test_unreadable_rows_are_skipped_with_a_warning(inst):
    await inst.seg(bri=10).sync()
    path = next(inst._push_log.path.glob("*.jsonl"))
    with open(path, "a") as f:
        f.write("not json\n")
        f.write(json.dumps({"schema": 99, "at": "x", "kind": "sync"}) + "\n")
    with pytest.warns(RuntimeWarning, match="skipped 2 row"):
        assert len(inst.push_log()) >= 1


# --- replay ------------------------------------------------------------------

async def test_replay_queues_a_logged_look_and_sync_restores_it(inst):
    await inst.seg(fx=9, pal=8, sx=40, rev=True).sync()
    await inst.seg(fx=2, pal=3, sx=200, rev=False).sync()
    inst.replay(-2)
    assert _seg(inst, "c0", 0).fx == 9  # queued, not yet pushed
    await inst.sync()
    for ctrl in ("c0", "c1"):
        for sid in (0, 1):
            seg = _seg(inst, ctrl, sid)
            assert (seg.fx, seg.pal, seg.sx, seg.rev) == (9, 8, 40, True)


async def test_replay_accepts_a_record(inst):
    await inst.seg(fx=9).sync()
    rec = inst.push_log()[-1]
    await inst.seg(fx=2).sync()
    await inst.replay(rec).sync()
    assert _seg(inst, "c1", 1).fx == 9


async def test_replay_restages_the_logged_layout(inst):
    await inst.seg(fx=9).sync()
    await inst.set_layout("whole").seg(fx=2).sync()
    assert inst.c0.n_seg == 1
    await inst.replay(-2).sync()
    assert inst.curr_layout == "main"
    assert inst.c0.active_layout == "main"
    assert [s.stop for s in inst.c0.state.seg] == [50, 100]
    assert "c0_b" in inst.seg_idx
    assert _seg(inst, "c0", 1).fx == 9


async def test_replay_then_sync_save_saves_the_replayed_look(inst):
    await inst.seg(fx=9).sync()
    await inst.seg(fx=2).sync()
    await inst.replay(-2).sync_save("again", id=30, prepend_layout=False)
    assert inst.c0.presets[30].seg[0].fx == 9


async def test_replay_without_a_registered_layout_queues_geometry_too(inst):
    await inst.seg(fx=9).sync()
    rec = inst.push_log()[-1]
    for pc in rec.controllers.values():
        pc.layout = None
    inst.layouts.clear()
    await inst.seg(fx=2).sync()
    await inst.replay(rec).sync()
    assert _seg(inst, "c0", 1).fx == 9
    assert (_seg(inst, "c0", 1).start, _seg(inst, "c0", 1).stop) == (50, 100)


async def test_replay_refuses_segments_that_dont_exist_and_queues_nothing(inst):
    await inst.seg(fx=9).sync()
    rec = inst.push_log()[-1]
    rec.controllers["c1"].layout = None
    inst.layouts["c1"].clear()
    rec.controllers["c1"].state["seg"].append({"id": 7, "fx": 9})
    with pytest.raises(ValueError, match=r"c1 has no segment\(s\) \[7\]"):
        inst.replay(rec)
    assert inst.c0.state.tocommand() == {}  # c0 was checked first but not staged


async def test_replay_counts_back_from_the_newest(inst):
    with pytest.raises(ValueError, match="count back"):
        inst.replay(0)
    n = len(inst.push_log(last=1000))
    with pytest.raises(IndexError, match="logged"):
        inst.replay(-(n + 1))


async def test_replay_warns_on_a_firmware_change(inst):
    await inst.seg(fx=9).sync()
    rec = inst.push_log()[-1]
    rec.controllers["c0"].ver = "0.13.0"
    with pytest.warns(RuntimeWarning, match="ran firmware 0.13.0"):
        inst.replay(rec)


async def test_replay_skips_controllers_that_arent_connected(inst):
    await inst.seg(fx=9).sync()
    rec = PushRecord.from_json(inst.push_log()[-1].to_json())
    rec.controllers["gone"] = rec.controllers.pop("c1")
    rec.controllers["gone"].key = "mac:000000000000"
    await inst.seg(fx=2).sync()
    with pytest.warns(RuntimeWarning, match=r"\['gone'\] took this push"):
        inst.replay(rec)
    await inst.sync()
    assert _seg(inst, "c0", 0).fx == 9
    assert _seg(inst, "c1", 0).fx == 2
