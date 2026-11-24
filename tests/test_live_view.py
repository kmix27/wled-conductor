"""Physical runs, live frames, views, and capturing a view."""

import numpy as np
import pytest

from conftest import build_live_frame, make_json_blob
from wled_conductor.boundary_finder import BusIdentity
from wled_conductor.colors import Color
from wled_conductor.config import ConfigError, InstallationConfig
from wled_conductor.installation import Installation
from wled_conductor.live_view import LiveFeedTimeout, LiveFrame, Stroke, View
from wled_conductor.models import Segment
from wled_conductor.runs import Run, bus_label, runs_for_bus

# Two strings of 130 on each controller: trunk 0-39, branch 40-129.
BUSES = [{"pin": [0], "start": 0, "len": 130}, {"pin": [1], "start": 130, "len": 130}]
IPS = {"t0": "10.0.9.10", "t1": "10.0.9.11"}


async def _tree(fake_wled, tmp_path, *, live_max=None):
    """A two-controller tree with trunk/branch boundaries on every bus."""
    for ip in IPS.values():
        blob = make_json_blob(ip, n_seg=2, seg_len=130, buses=BUSES)
        if live_max is not None:
            blob["_live_max"] = live_max
        fake_wled._blobs[ip] = blob
    cfg = {
        name: {
            "ip": ip,
            "named_segments": {
                "string": [
                    ("%s_s0" % name, Segment(id=0, start=0, stop=130)),
                    ("%s_s1" % name, Segment(id=1, start=130, stop=260)),
                ]
            },
        }
        for name, ip in IPS.items()
    }
    inst = await Installation.create(cfg, boundary_store_path=tmp_path / "boundaries.json")
    for name in IPS:
        await inst.mark_bus_bounds(name)
        await inst.mark_uniform_boundary(name, "trunk_end", 39)
        await inst.mark_uniform_boundary(name, "branch_start", 40)
    return inst


# --- runs ----------------------------------------------------------------------


def test_run_id_and_geometry():
    run = Run("t0", BusIdentity((12, 13)), "trunk", start=140, stop=180, bus_start=130)
    assert run.id == "t0.pin12-13.trunk"
    assert (run.len, run.local_start) == (40, 10)
    assert 140 in run and 179 in run and 180 not in run


def test_runs_for_bus_offsets_regions_by_the_bus_start():
    runs = runs_for_bus("c", BusIdentity((4,)), 100, [("unnamed", 0, 9), ("a", 10, 19), ("unnamed_2", 20, 29)])
    assert [(r.stem, r.start, r.stop) for r in runs] == [
        ("unnamed", 100, 110),
        ("a", 110, 120),
        ("unnamed_2", 120, 130),
    ]
    assert bus_label(BusIdentity((4,))) == "pin4"


async def test_runs_partition_every_bus(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    runs = await inst.runs("t0")
    assert [(r.id, r.start, r.stop) for r in runs] == [
        ("t0.pin0.trunk", 0, 40),
        ("t0.pin0.branch", 40, 130),
        ("t0.pin1.trunk", 130, 170),
        ("t0.pin1.branch", 170, 260),
    ]
    assert [r.ctrl for r in await inst.runs()] == ["t0"] * 4 + ["t1"] * 4
    with pytest.raises(KeyError):
        await inst.runs("nope")


# --- live frames ---------------------------------------------------------------


def test_live_frame_parse_1d_and_stride():
    frame = LiveFrame.parse(b"L\x01" + bytes([1, 2, 3] * 520), led_count=1040)
    assert frame.pixels.shape == (520, 3)
    assert frame.stride == 2
    assert (frame.width, frame.height) == (None, None)
    # A count that doesn't divide evenly still rounds to the firmware's stride.
    assert LiveFrame.parse(b"L\x01" + bytes(3 * 520), led_count=1041).stride == 2
    assert LiveFrame.parse(b"L\x01" + bytes(3 * 400), led_count=400).stride == 1


def test_live_frame_parse_2d_and_rejects_garbage():
    frame = LiveFrame.parse(b"L\x02\x04\x02" + bytes(3 * 8), led_count=8)
    assert (frame.width, frame.height, len(frame.pixels)) == (4, 2, 8)
    for bad in (b"", b"X\x01\x00\x00\x00", b"L\x07" + bytes(3), b"L\x01"):
        with pytest.raises(ValueError):
            LiveFrame.parse(bad, led_count=1)


def test_led_colors_interpolate_unsampled_leds():
    # Stride 2: LEDs 0, 2, 4 sent as 0, 100, 200; LED 5 is past the last sample.
    frame = LiveFrame(6, np.array([[0, 0, 0], [100, 0, 0], [200, 0, 0]], dtype=np.uint8))
    colors, sampled = frame.led_colors(np.arange(6))
    assert colors[:, 0].tolist() == [0, 50, 100, 150, 200, 200]
    assert sampled.tolist() == [True, False, True, False, True, False]


# --- the view model ------------------------------------------------------------


def test_stroke_positions_are_evenly_spaced_mid_share():
    pos = Stroke("r", (0, 0), (0, 4)).positions(4)
    assert pos.tolist() == [[0, 0.5], [0, 1.5], [0, 2.5], [0, 3.5]]


def test_view_json_round_trip_and_validation():
    view = View([Stroke("t0.pin0.trunk", (0, 0), (0, 40)), Stroke("t0.pin0.branch", (0, 40), (5.5, 90))])
    assert View.from_json(view.to_json(), "v") == view
    bad = [
        [],
        {"strokes": [{"run": "a", "start": [0, 0]}]},
        {"strokes": [{"run": "a", "start": [0, 0], "end": [1, True]}]},
        {"strokes": [{"run": "a", "start": [0, 0], "end": [1, 1], "rev": True}]},
        {"strokes": [], "extra": 1},
        {"strokes": [{"run": "a", "start": [0, 0], "end": [0, 1]}, {"run": "a", "start": [1, 0], "end": [1, 1]}]},
    ]
    for obj in bad:
        with pytest.raises(ValueError):
            View.from_json(obj, "v")


def test_columns_put_each_bus_in_a_column_with_a_gap_between_controllers():
    runs = [
        Run("t0", BusIdentity((0,)), "trunk", 0, 40, 0),
        Run("t0", BusIdentity((0,)), "branch", 40, 130, 0),
        Run("t0", BusIdentity((1,)), "trunk", 130, 170, 130),
        Run("t1", BusIdentity((0,)), "trunk", 0, 40, 0),
    ]
    view = View.columns(runs, spacing=10)
    assert [(s.run, s.start, s.end) for s in view.strokes] == [
        ("t0.pin0.trunk", (0, 0.0), (0, 40.0)),
        ("t0.pin0.branch", (0, 40.0), (0, 130.0)),
        ("t0.pin1.trunk", (10, 0.0), (10, 40.0)),
        ("t1.pin0.trunk", (30, 0.0), (30, 40.0)),
    ]


def test_config_round_trips_views(tmp_path):
    cfg = InstallationConfig.from_dict({"t0": {"ip": "10.0.9.10"}})
    cfg.views["cols"] = View([Stroke("t0.pin0.trunk", (0, 0), (0, 40))])
    path = tmp_path / "tree.json"
    cfg.save(path=path)
    text = path.read_text()
    assert '{"run": "t0.pin0.trunk", "start": [0, 0], "end": [0, 40]}' in text
    assert InstallationConfig.load(path=path).views == cfg.views
    # No views, no "views" key.
    assert "views" not in InstallationConfig.from_dict({"t0": {"ip": "x"}}).to_json()


def test_config_rejects_a_malformed_view():
    with pytest.raises(ConfigError, match="views.cols"):
        InstallationConfig.from_json({"schema": 1, "controllers": {}, "views": {"cols": {"strokes": [1]}}})
    with pytest.raises(ConfigError):
        InstallationConfig.from_json({"schema": 1, "controllers": {}, "views": []})


# --- generating and capturing --------------------------------------------------


async def test_generate_view_writes_the_config_and_refuses_overwrite(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    view = await inst.generate_view(spacing=8)
    assert inst.cfg.views["columns"] is view
    assert len(view.strokes) == 8
    assert view.strokes[-1].start == (32, 40.0)  # 0, 8, then a gap: 24, 32
    with pytest.raises(ValueError, match="overwrite"):
        await inst.generate_view()
    await inst.generate_view(spacing=4, overwrite=True)
    assert inst.cfg.views["columns"].strokes[-1].start == (16, 40.0)


async def test_capture_view_places_live_colors(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    await inst.set_layout("string").sync()
    inst.t0.set_primary_color(Color(255, 0, 0), seg_id=0)
    await inst.t0.update()
    await inst.generate_view()

    cap = await inst.capture_view("columns")
    assert set(cap.frames) == {"t0", "t1"}
    assert cap.layouts == {"t0": "string", "t1": "string"}
    assert [s.n for s in cap.segments["t0"]] == ["t0_s0", "t0_s1"]

    leds = cap.leds()
    assert len(leds["index"]) == 2 * 260
    first = (leds["ctrl"] == "t0") & (leds["index"] < 130)
    assert (leds["rgb"][first] == [255, 0, 0]).all()
    assert leds["sampled"].all()

    labels = {name: (ctrl, tuple(xy)) for ctrl, name, xy, _ in cap.segment_labels()}
    assert labels["t0_s0"] == ("t0", (0.0, 85.0))  # middle of the longest run, the branch
    # Every string is one segment: a tick at each column's bottom and top,
    # none at the trunk/branch joint.
    ticks = cap.segment_edges()
    assert len(ticks) == 4 * 2
    assert sorted({float(a[1]) for a, _ in ticks}) == [0.0, 130.0]


async def test_capture_view_reports_stride_and_interpolates(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path, live_max=130)
    await inst.generate_view()
    cap = await inst.capture_view("columns")
    assert cap.frames["t0"].stride == 2
    leds = cap.leds()
    assert leds["sampled"].sum() == len(leds["sampled"]) // 2


async def test_capture_view_errors(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    with pytest.raises(KeyError):
        await inst.capture_view("columns")
    inst.cfg.views["bad"] = View([Stroke("t0.pin0.roots", (0, 0), (0, 1))])
    with pytest.raises(ValueError, match="t0.pin0.roots"):
        await inst.capture_view("bad")
    await inst.generate_view()
    fake_wled._blobs[IPS["t1"]]["_live_timeout"] = True
    with pytest.raises(LiveFeedTimeout):
        await inst.capture_view("columns")


async def test_capture_view_warns_for_disconnected_controllers_and_ledmaps(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    await inst.generate_view()
    inst.cfg.views["columns"].strokes.append(Stroke("h0.pin2.unnamed", (99, 0), (99, 10)))
    fake_wled._blobs[IPS["t0"]]["state"]["ledmap"] = 1
    with pytest.warns(RuntimeWarning) as record:
        cap = await inst.capture_view("columns")
    messages = " ".join(str(w.message) for w in record)
    assert "['h0'] not connected" in messages and "t0: ledmap 1" in messages
    assert set(cap.frames) == {"t0", "t1"}


async def test_plot_draws_a_capture(fake_wled, tmp_path):
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _tree(fake_wled, tmp_path, live_max=130)
    await inst.set_layout("string").sync()
    await inst.generate_view()
    ax = (await inst.capture_view("columns")).plot()
    assert "t0: string, every 2nd LED sent" in ax.get_title()
    assert {t.get_text() for t in ax.texts} == {"t0_s0", "t0_s1", "t1_s0", "t1_s1"}
    assert len(ax.collections) == 3  # interpolated dots, sampled dots, segment edges
    plt.close(ax.figure)


def test_fake_live_frame_matches_firmware_shape():
    blob = make_json_blob("10.0.9.99", n_seg=2, seg_len=520)
    data = build_live_frame(blob)
    assert data[:2] == b"L\x01" and (len(data) - 2) // 3 == 520


async def test_capture_view_names_no_layout_that_isnt_confirmed_live(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    await inst.set_layout("string").sync()
    await inst.generate_view()
    # Someone rebuilt t1's segments in the WLED app, unnamed; create()
    # would leave its stored layout unconfirmed, with no names.
    for seg in fake_wled._blobs[IPS["t1"]]["state"]["seg"]:
        seg.pop("n", None)
    inst.t1.active_layout_source = "stored"
    inst.t1.named_seg_index = {}
    cap = await inst.capture_view("columns")
    assert cap.layouts == {"t0": "string", "t1": None}
    labels = {name for ctrl, name, *_ in cap.segment_labels() if ctrl == "t1"}
    assert labels == {"t1 seg 0", "t1 seg 1"}
