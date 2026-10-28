"""Recording a stream: frames to .npz, with a sidecar that can replay the look."""

import asyncio
import json

import numpy as np
import pytest

from conftest import make_json_blob
from wled_conductor.colors import Color
from wled_conductor.config import InstallationConfig
from wled_conductor.installation import Installation
from wled_conductor.models import Segment
from wled_conductor.recording import Recording

IP = "10.0.8.10"
BUSES = [{"pin": [0], "start": 0, "len": 130}, {"pin": [1], "start": 130, "len": 130}]


async def _tree(fake_wled, tmp_path, **blob_extra):
    blob = make_json_blob(IP, n_seg=2, seg_len=130, buses=BUSES)
    blob["cfg"]["light"] = {"gc": {"bri": 1, "col": 2.8, "val": 2.8}}
    blob["cfg"]["hw"]["led"]["maxpwr"] = 5000
    blob["cfg"]["hw"]["led"]["ins"][0]["ledma"] = 55
    blob.update(blob_extra)
    fake_wled._blobs[IP] = blob
    cfg = InstallationConfig.from_dict({
        "t0": {
            "ip": IP,
            "named_segments": {
                "string": [
                    ("t0_s0", Segment(id=0, start=0, stop=130)),
                    ("t0_s1", Segment(id=1, start=130, stop=260)),
                ]
            },
        }
    })
    cfg.name = "tree"
    inst = await Installation.create(cfg, boundary_store_path=tmp_path / "b.json")
    await inst.mark_bus_bounds("t0")
    await inst.mark_uniform_boundary("t0", "trunk_end", 39)
    await inst.mark_uniform_boundary("t0", "branch_start", 40)
    await inst.set_layout("string").sync()
    await inst.generate_view()
    return inst


async def test_record_writes_frames_and_a_sidecar_that_loads_back(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    inst.t0.set_primary_color(Color(255, 0, 0), seg_id=0)
    await inst.sync()
    stream = await inst.stream_view("columns")
    rec = await stream.record(0.1, label="red trunk")
    assert stream.feeds["t0"].running  # the stream keeps going
    await stream.stop()

    assert rec.path.parent == tmp_path / ".wled_conductor" / "recordings" / "tree"
    frames, t = rec.frames("t0"), rec.times("t0")
    assert frames.dtype == np.uint8 and frames.shape[1:] == (260, 3) and len(frames) == len(t) > 3
    assert (np.diff(t) > 0).all() and 0 <= t[0] and t[-1] <= 0.2
    assert (frames[:, 0] == [255, 0, 0]).all()

    meta = rec.meta
    c = meta["controllers"]["t0"]
    assert (c["led_count"], c["pixels"], c["stride"], c["frames"]) == (260, 260, 1, len(frames))
    assert c["layout"] == "string" and c["segment_names"] == {"0": "t0_s0", "1": "t0_s1"}
    assert c["output"]["gamma"] == {"bri": 1, "col": 2.8, "val": 2.8}
    assert c["output"]["led"]["maxpwr"] == 5000 and c["output"]["buses"][0]["ledma"] == 55
    assert meta["label"] == "red trunk" and meta["view"]["name"] == "columns"
    assert meta["runs"]["t0.pin0.trunk"] == {"ctrl": "t0", "start": 0, "stop": 40}
    # The look at the start, by name, and the command that produced it.
    start = meta["states"][0]
    assert start["t"] == 0.0 and start["ctrl"] == "t0"
    assert start["look"][0]["col"][0] == [255, 0, 0]
    assert start["look"][0]["fx"]["key"] and start["look"][0]["pal"]["key"]
    assert c["push"]["kind"] == "sync" and c["push"]["command"]["seg"][0]["col"][0] == [255, 0, 0]
    assert meta["pushes"] == []

    loaded = Recording.load(rec.path)
    assert loaded.meta == json.loads((rec.path / "recording.json").read_text())
    assert np.array_equal(loaded.frames("t0"), frames)
    assert [r.id for r in inst.recordings()] == [rec.id]
    assert "red trunk" in str(inst.recordings())


async def test_positions_follow_the_view_and_the_stride(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path, _live_max=130)
    rec = await inst.record_view("columns", 0.05)
    c = rec.meta["controllers"]["t0"]
    assert (c["pixels"], c["stride"]) == (130, 2)
    xy = rec.positions("t0")
    cap = await inst.capture_view("columns")
    leds = cap.leds()
    # Frame pixel k is LED 2k: same place the capture puts that LED.
    for k in (0, 19, 20, 64, 65, 129):
        i = int(np.flatnonzero(leds["index"] == 2 * k)[0])
        assert np.allclose(xy[k], leds["xy"][i])


async def test_unplaced_pixels_have_no_position(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    view = inst.cfg.views["columns"]
    view.strokes[:] = [s for s in view.strokes if s.run == "t0.pin0.trunk"]
    rec = await inst.record_view("columns", 0.02)
    xy = rec.positions("t0")
    assert not np.isnan(xy[:40]).any() and np.isnan(xy[40:]).all()


async def test_fps_caps_the_frames_kept(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    rec = await inst.record_view("columns", 0.3, fps=10)
    assert 1 <= rec.meta["controllers"]["t0"]["frames"] <= 4
    assert rec.meta["fps"] == 10
    assert (np.diff(rec.times("t0")) >= 0.09).all()


async def test_pushes_and_state_changes_while_recording_are_kept(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")

    async def push_later():
        await asyncio.sleep(0.05)
        inst.t0.set_primary_color(Color(0, 0, 255), seg_id=1)
        await inst.sync()

    task = asyncio.ensure_future(push_later())
    rec = await stream.record(0.2)
    await task
    await stream.stop()

    pushes = rec.meta["pushes"]
    assert len(pushes) == 1 and pushes[0]["t"] > 0
    assert pushes[0]["record"]["controllers"]["t0"]["command"]["seg"][0]["col"][0] == [0, 0, 255]
    later = [s for s in rec.meta["states"] if s["t"] > 0]
    assert later and later[-1]["look"][1]["col"][0] == [0, 0, 255]
    # The frames show it from then on.
    frames, t = rec.frames("t0"), rec.times("t0")
    assert (frames[t > pushes[0]["t"] + 0.03][:, 130] == [0, 0, 255]).all()


async def test_an_edit_outside_the_installation_has_no_command(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    fake_wled._blobs[IP]["state"]["seg"][0]["col"] = [[0, 255, 0]]  # e.g. the WLED app
    rec = await inst.record_view("columns", 0.02)
    assert rec.meta["controllers"]["t0"]["push"] is None
    assert rec.push.controllers["t0"].command == {}


async def test_replaying_a_recording_brings_back_its_look(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    inst.t0.set_primary_color(Color(255, 0, 255), seg_id=1)
    await inst.sync()
    rec = await inst.record_view("columns", 0.02)
    inst.t0.set_primary_color(Color(0, 0, 0), seg_id=1)
    await inst.sync()

    await inst.replay(rec.push).sync()
    assert fake_wled._blobs[IP]["state"]["seg"][1]["col"][0] == [255, 0, 255]


async def test_a_feed_with_no_frames_warns(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    fake_wled._blobs[IP]["_live_taken"] = True
    await asyncio.sleep(0.02)
    with pytest.warns(RuntimeWarning, match="no frames from"):
        rec = await stream.record(0.05)
    await stream.stop()
    assert rec.frames("t0").shape == (0, 260, 3)


async def test_record_view_closes_its_stream(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    await inst.record_view("columns", 0.02)
    sock = fake_wled._blobs[IP]["_live_sockets"][-1]
    n = len(sock.sent)
    await asyncio.sleep(0.02)
    assert len(sock.sent) == n
    assert inst._recorders == set()
