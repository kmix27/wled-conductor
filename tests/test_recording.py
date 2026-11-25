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
from wled_conductor.palette_defs import BUILTIN_PALETTES
from wled_conductor.recording import Recording, canonical_look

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


# --- canonical looks -----------------------------------------------------------

# Rainbow uses a palette and declares no colour slots; Blink uses neither.
RICH = {
    "effects": ["Solid", "Blink", "Breathe", "Colorloop", "Rainbow"],
    "fxdata": ["", "!,Duty cycle;;;01", "!;!,!;!;01", "!,Saturation;;!;01", "!,Size;;!"],
    "palettes": [p.name for p in BUILTIN_PALETTES],
    "_palx_entries": {8: [[0, 0, 0, 0], [128, 255, 0, 0], [255, 255, 255, 255]]},
}
SOLID, BLINK, RAINBOW = 0, 1, 4


async def _rich_tree(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path, **RICH)
    return inst


def _seg(**kw):
    base = dict(id=0, start=0, stop=130, on=True, bri=255, fx=RAINBOW, sx=100, ix=50, c1=1, c2=2, c3=3,
                o1=False, o2=False, o3=False, pal=8, si=0, cct=127, grp=1, spc=0, of=0, rev=False, mi=False,
                col=[[255, 0, 0], [0, 0, 255], [0, 255, 0]])
    base.update(kw)
    return Segment(**base)


async def test_canonical_look_keeps_only_what_renders(fake_wled, tmp_path):
    inst = await _rich_tree(fake_wled, tmp_path)
    dev = inst.t0

    blink = canonical_look(dev, _seg(fx=BLINK))
    assert blink["fx"] == "Blink" and blink["relevance"] == "declared"
    assert blink["params"] == {"speed": 100, "duty_cycle": 50}  # c1-c3, o1-o3 are dormant
    assert "pal" not in blink and "col" not in blink

    lava = canonical_look(dev, _seg(pal=8))
    assert lava["pal"] == "Lava" and "col" not in lava  # Rainbow draws no slot itself
    # ... but a palette built from the segment's colours brings them in.
    assert set(canonical_look(dev, _seg(pal=3))["col"]) == {"0", "1"}
    assert set(canonical_look(dev, _seg(pal=4))["col"]) == {"0", "1", "2"}

    solid = canonical_look(dev, _seg(fx=SOLID))
    assert solid["relevance"] == "fallback" and set(solid["col"]) == {"0", "1", "2"}
    assert canonical_look(dev, _seg(on=False)) == {"on": False}


async def test_same_look_whatever_brightness_or_dormant_fields(fake_wled, tmp_path):
    inst = await _rich_tree(fake_wled, tmp_path)
    dev = inst.t0
    a = canonical_look(dev, _seg(bri=1, c1=0, col=[[255, 0, 0], [1, 2, 3], [4, 5, 6]]))
    b = canonical_look(dev, _seg(bri=255, c1=200, col=[[9, 9, 9], [7, 7, 7], [0, 0, 0]], id=3))
    assert a == b
    assert canonical_look(dev, _seg(sx=101)) != a


async def test_recording_stores_gradients_specs_hash_and_repeats(fake_wled, tmp_path):
    inst = await _rich_tree(fake_wled, tmp_path)
    await inst.seg(fx=inst.fx.Rainbow(speed=100), pal=inst.palettes.Lava).sync()
    first = await inst.record_view("columns", 0.02)
    inst.bri(10)  # brightness isn't part of the look
    await inst.sync()
    second = await inst.record_view("columns", 0.02)
    await inst.seg(pal=inst.palettes.Party).sync()
    third = await inst.record_view("columns", 0.02)

    look = first.meta["states"][0]["look"][0]
    assert look["pal"]["stops"] == [[0, 0, 0, 0], [128, 255, 0, 0], [255, 255, 255, 255]]
    assert first.meta["controllers"]["t0"]["effects"]["Rainbow"]["params"]["size"] == {
        "slot": "ix", "label": "Size", "kind": "slider", "max": 255, "default": 128,
    }
    assert first.meta["look_hash"] == second.meta["look_hash"] != third.meta["look_hash"]
    assert [r.meta["repeat"] for r in (first, second, third)] == [0, 1, 0]
    index = (first.path.parent / "index.jsonl").read_text().splitlines()
    assert [json.loads(row)["id"] for row in index] == [first.id, second.id, third.id]


async def test_repeats_count_recordings_made_before_the_index(fake_wled, tmp_path):
    inst = await _rich_tree(fake_wled, tmp_path)
    first = await inst.record_view("columns", 0.02)
    (first.path.parent / "index.jsonl").unlink()
    second = await inst.record_view("columns", 0.02)
    assert second.meta["repeat"] == 1


# --- where a recording goes ------------------------------------------------------


async def test_a_relative_folder_is_under_the_installations_recordings(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    home = await inst.record_view("columns", 0.02)
    rain = await inst.record_view("columns", 0.02, label="rain", folder="rain/takes")

    root = tmp_path / ".wled_conductor" / "recordings" / "tree"
    assert home.path.parent == root
    assert rain.path.parent == root / "rain" / "takes"
    # Each folder lists, and indexes, only its own recordings.
    assert [r.id for r in inst.recordings()] == [home.id]
    assert [r.id for r in inst.recordings(folder="rain/takes")] == [rain.id]
    index = (rain.path.parent / "index.jsonl").read_text().splitlines()
    assert [json.loads(row)["id"] for row in index] == [rain.id]
    assert [json.loads(row)["id"] for row in (root / "index.jsonl").read_text().splitlines()] == [home.id]


async def test_an_absolute_folder_is_used_as_is(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    rec = await stream.record(0.02, folder=tmp_path / "elsewhere")
    await stream.stop()
    assert rec.path.parent == tmp_path / "elsewhere"
    assert (tmp_path / "elsewhere" / "index.jsonl").is_file()
    assert [r.id for r in inst.recordings(folder=tmp_path / "elsewhere")] == [rec.id]


async def test_repeats_count_within_the_folder(fake_wled, tmp_path):
    inst = await _rich_tree(fake_wled, tmp_path)
    home = await inst.record_view("columns", 0.02)
    first = await inst.record_view("columns", 0.02, folder="sweep")
    second = await inst.record_view("columns", 0.02, folder="sweep")
    assert home.meta["look_hash"] == first.meta["look_hash"] == second.meta["look_hash"]
    assert [r.meta["repeat"] for r in (home, first, second)] == [0, 0, 1]
    # A folder's index rebuilds from its own sidecars.
    (second.path.parent / "index.jsonl").unlink()
    third = await inst.record_view("columns", 0.02, folder="sweep")
    assert third.meta["repeat"] == 2


# --- open-ended recording, written in chunks -------------------------------------


async def test_an_open_ended_recording_runs_until_stopped(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    inst.t0.set_primary_color(Color(255, 0, 0), seg_id=0)
    await inst.sync()
    stream = await inst.stream_view("columns")
    recorder = await stream.start_recording(label="open")
    assert recorder.running and recorder.path.is_dir()
    await asyncio.sleep(0.1)
    n, size, elapsed = recorder.frames["t0"], recorder.size, recorder.elapsed
    assert n > 3 and size == n * 260 * 3 and 0.1 <= elapsed < 0.5
    assert "recording" in stream.status
    # Not complete yet: no sidecar, so it isn't listed.
    assert not (recorder.path / "recording.json").exists()
    assert inst.recordings() == []

    rec = await recorder.stop()
    assert not recorder.running and await recorder.stop() is rec
    assert stream.feeds["t0"]._sinks == set() and inst._recorders == set()
    await stream.stop()
    assert rec.path == recorder.path and rec.label == "open"
    assert len(rec.frames("t0")) == rec.meta["controllers"]["t0"]["frames"] >= n
    assert (rec.frames("t0")[:, 0] == [255, 0, 0]).all()
    assert rec.meta["seconds"] >= elapsed
    assert [r.id for r in inst.recordings()] == [rec.id]


async def test_frames_go_to_disk_in_chunks(fake_wled, tmp_path, monkeypatch):
    monkeypatch.setattr("wled_conductor.recording.CHUNK_BYTES", 2000)
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    recorder = await stream.start_recording()
    await asyncio.sleep(0.1)
    part = recorder.path / "frames_t0.part"
    frame = 260 * 3
    # Only what hasn't filled a chunk yet stays in memory.
    assert part.stat().st_size >= 2 * frame
    assert recorder.size - part.stat().st_size < 2000 + frame
    rec = await recorder.stop()
    await stream.stop()
    assert sorted(p.name for p in rec.path.iterdir()) == ["frames.npz", "recording.json"]
    frames = rec.frames("t0")
    assert frames.shape == (rec.meta["controllers"]["t0"]["frames"], 260, 3)
    assert len(rec.times("t0")) == len(frames)
    assert Recording.load(rec.path).frames("t0").shape == frames.shape


async def test_a_cancelled_recording_leaves_nothing(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    task = asyncio.ensure_future(stream.record(5))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    folder = tmp_path / ".wled_conductor" / "recordings" / "tree"
    assert (not folder.exists() or list(folder.iterdir()) == []) and inst._recorders == set()
    assert stream.feeds["t0"]._sinks == set()
    await stream.stop()


async def test_stopping_the_stream_writes_its_open_recording(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    recorder = await stream.start_recording()
    await asyncio.sleep(0.03)
    await stream.stop()
    assert not recorder.running
    assert [r.id for r in inst.recordings()] == [recorder.path.name]
