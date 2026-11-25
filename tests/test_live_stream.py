"""Streaming: LiveFeed over a long-lived socket, and ViewStream."""

import asyncio

import pytest

from conftest import make_json_blob
from wled_conductor.colors import Color
from wled_conductor.installation import Installation
from wled_conductor.live_stream import LiveFeed
from wled_conductor.live_view import LiveFeedTimeout
from wled_conductor.models import Segment

IP = "10.0.7.10"
BUSES = [{"pin": [0], "start": 0, "len": 130}, {"pin": [1], "start": 130, "len": 130}]


async def _tree(fake_wled, tmp_path):
    fake_wled._blobs[IP] = make_json_blob(IP, n_seg=2, seg_len=130, buses=BUSES)
    cfg = {
        "t0": {
            "ip": IP,
            "named_segments": {
                "string": [("t0_s0", Segment(id=0, start=0, stop=130)), ("t0_s1", Segment(id=1, start=130, stop=260))]
            },
        }
    }
    inst = await Installation.create(cfg, boundary_store_path=tmp_path / "b.json")
    await inst.mark_bus_bounds("t0")
    await inst.mark_uniform_boundary("t0", "trunk_end", 39)
    await inst.mark_uniform_boundary("t0", "branch_start", 40)
    await inst.set_layout("string").sync()
    await inst.generate_view()
    return inst


async def _until(cond, timeout=1.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        assert asyncio.get_running_loop().time() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


# --- LiveFeed ------------------------------------------------------------------


async def test_feed_receives_frames_and_state_until_stopped(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    feed = LiveFeed(inst.t0)
    feed.start()
    await _until(lambda: feed.frame_count >= 3 and feed.state is not None)
    assert feed.running and not feed.stalled
    assert feed.frame.led_count == 260
    assert [s["n"] for s in feed.state["seg"]] == ["t0_s0", "t0_s1"]
    sock = fake_wled._blobs[IP]["_live_sockets"][-1]
    assert sock.sent == [{"lv": True}]

    # A state change arrives as a push on the same socket.
    fake_wled._blobs[IP]["state"]["seg"][0]["bri"] = 77
    await _until(lambda: feed.state["seg"][0]["bri"] == 77)
    assert feed.state_count >= 2

    await feed.stop()
    assert not feed.running
    n = feed.frame_count
    await asyncio.sleep(0.03)
    assert feed.frame_count == n


async def test_feed_reports_a_taken_feed_and_reclaims_it(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    feed = LiveFeed(inst.t0, stall_after=0.05)
    feed.start()
    await _until(lambda: feed.frame_count > 0)
    fake_wled._blobs[IP]["_live_taken"] = True
    await _until(lambda: feed.stalled)
    n = feed.frame_count
    await feed.reclaim()
    await _until(lambda: feed.frame_count > n)
    assert not feed.stalled
    assert fake_wled._blobs[IP]["_live_sockets"][-1].sent == [{"lv": True}, {"lv": True}]
    await feed.stop()


async def test_feed_records_a_closed_socket_and_reclaim_reconnects(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    feed = LiveFeed(inst.t0)
    fake_wled._blobs[IP]["_live_close"] = True
    await feed.start()
    assert not feed.running and isinstance(feed.error, ConnectionError)
    del fake_wled._blobs[IP]["_live_close"]
    await feed.reclaim()
    await _until(lambda: feed.frame_count > 0)
    assert feed.error is None and len(fake_wled._blobs[IP]["_live_sockets"]) == 2
    await feed.stop()


# --- ViewStream ----------------------------------------------------------------


async def test_stream_view_capture_follows_pushed_state(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    cap = stream.capture()
    assert cap.layouts == {"t0": "string"}
    assert {name for _, name, *_ in cap.segment_labels()} == {"t0_s0", "t0_s1"}

    # Someone recolors segment 0 in the WLED app: the next frame shows it.
    fake_wled._blobs[IP]["state"]["seg"][0]["col"] = [[0, 0, 255]]
    await _until(lambda: (stream.capture().leds()["rgb"][0] == [0, 0, 255]).all())

    # ... then resizes it: the layout no longer holds, so its names go.
    fake_wled._blobs[IP]["state"]["seg"][0]["stop"] = 100
    await _until(lambda: stream.capture().layouts == {"t0": None})
    assert {name for _, name, *_ in stream.capture().segment_labels()} == {"t0_s0", "t0_s1"}  # WLED's own n
    for seg in fake_wled._blobs[IP]["state"]["seg"]:
        seg.pop("n")
    await _until(lambda: {n for _, n, *_ in stream.capture().segment_labels()} == {"t0 seg 0", "t0 seg 1"})
    await stream.stop()
    assert not any(f.running for f in stream.feeds.values())


async def test_stream_view_times_out_and_closes_when_the_feed_is_held(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    fake_wled._blobs[IP]["_live_held"] = True
    with pytest.raises(LiveFeedTimeout, match="t0"):
        await inst.stream_view("columns", timeout=0.1)
    sock = fake_wled._blobs[IP]["_live_sockets"][-1]
    n = len(sock.sent)
    await asyncio.sleep(0.02)
    assert len(sock.sent) == n and sock.sent == [{"lv": True}]


async def test_stream_widget_recolors_in_place_and_reports_status(fake_wled, tmp_path):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns", fps=1000)
    stream.widget  # builds the figure and starts drawing
    await _until(lambda: stream._plot is not None)
    dots = list(stream._plot._dots)
    overlay = list(stream._plot._overlay)
    assert "t0: string" in stream._ax.get_title()

    inst.t0.set_primary_color(Color(0, 255, 0), seg_id=1)
    await inst.t0.update()
    await _until(lambda: stream._plot._overlay != overlay)
    assert stream._plot._dots == dots  # recolored, not redrawn
    await _until(lambda: (dots[-1].get_facecolor()[-1][:3] == [0, 1, 0]).all())

    await _until(lambda: "frames/s" in stream.status, timeout=2.0)
    fake_wled._blobs[IP]["_live_taken"] = True
    stream.stall_after = 0.05
    await _until(lambda: "another client" in stream.status)
    await stream.reclaim()
    await _until(lambda: "another client" not in stream.status, timeout=2.0)

    await stream.stop()
    assert stream.status == "t0: stopped"
    stream.render()  # safe after stop
    plt.close("all")


def _shaped_views(inst):
    """Add a wide (250 x 100) and a tall (100 x 250) view of t0's runs."""
    from wled_conductor.live_view import Stroke, View

    def view(flip):
        pts = [
            ("t0.pin0.trunk", (0, 0), (100, 0)),
            ("t0.pin0.branch", (100, 0), (250, 0)),
            ("t0.pin1.trunk", (0, 100), (100, 100)),
            ("t0.pin1.branch", (100, 100), (250, 100)),
        ]
        f = (lambda p: p[::-1]) if flip else (lambda p: p)
        return View([Stroke(run, f(a), f(b)) for run, a, b in pts])

    inst.cfg.views["wide"] = view(False)
    inst.cfg.views["tall"] = view(True)


def _figure_matches_axes(ax):
    """The figure has the shape of the axes' data limits."""
    w, h = ax.figure.get_size_inches()
    (x0, x1), (y0, y1) = ax.get_xlim(), ax.get_ylim()
    return h / w == pytest.approx((y1 - y0) / (x1 - x0), rel=1e-6)


@pytest.mark.parametrize("name", ["wide", "tall"])
async def test_stream_figure_takes_the_views_shape(fake_wled, tmp_path, name):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _tree(fake_wled, tmp_path)
    _shaped_views(inst)
    stream = await inst.stream_view(name, fps=1000)
    stream.widget
    await _until(lambda: stream._plot is not None)
    w, h = stream.fig.get_size_inches()
    assert (w > h) == (name == "wide")
    assert _figure_matches_axes(stream._ax)
    await stream.stop()
    plt.close("all")


@pytest.mark.parametrize("name", ["wide", "tall"])
async def test_capture_plot_takes_the_views_shape(fake_wled, tmp_path, name):
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _tree(fake_wled, tmp_path)
    _shaped_views(inst)
    ax = (await inst.capture_view(name)).plot()
    assert _figure_matches_axes(ax)
    plt.close("all")


# --- shared feeds ----------------------------------------------------------------


def _sockets(fake_wled):
    return fake_wled._blobs[IP].get("_live_sockets", [])


async def test_streams_share_one_feed_per_controller(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    a = await inst.stream_view("columns")
    b = await inst.stream_view("columns")
    assert a.feeds["t0"] is b.feeds["t0"] and len(_sockets(fake_wled)) == 1

    # Stopping one leaves the feed to the other.
    await a.stop()
    assert "stopped" in a.status
    feed = b.feeds["t0"]
    n = feed.frame_count
    await _until(lambda: feed.frame_count > n)
    assert feed.running

    await b.stop()
    assert not feed.running and inst._feeds == {}
    # A new stream opens a new feed.
    c = await inst.stream_view("columns")
    assert c.feeds["t0"] is not feed and len(_sockets(fake_wled)) == 2
    await c.stop()


async def test_stopping_a_stream_twice_releases_once(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    a = await inst.stream_view("columns")
    b = await inst.stream_view("columns")
    await a.stop()
    await a.stop()
    assert b.feeds["t0"].running
    await b.stop()


async def test_a_recording_keeps_its_feed_when_another_stream_stops(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    watching = await inst.stream_view("columns")
    recording = await inst.stream_view("columns")
    recorder = await recording.start_recording()
    await watching.stop()
    n = recorder.frames["t0"]
    await _until(lambda: recorder.frames["t0"] > n)
    rec = await recorder.stop()
    await recording.stop()
    assert rec.meta["controllers"]["t0"]["frames"] > n


async def test_record_view_and_capture_view_use_a_running_feed(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    rec = await inst.record_view("columns", 0.05)
    assert rec.meta["controllers"]["t0"]["frames"] > 0
    assert stream.feeds["t0"].running and len(_sockets(fake_wled)) == 1

    # A one-off frame fetch would take the feed from the stream; the
    # capture reads the stream's feed instead.
    fake_wled._blobs[IP]["_live_timeout"] = True
    fake_wled._blobs[IP]["state"]["seg"][0]["col"] = [[0, 0, 255]]
    await _until(lambda: stream.feeds["t0"].state["seg"][0]["col"][0] == [0, 0, 255])
    cap = await inst.capture_view("columns")
    assert cap.layouts == {"t0": "string"}
    assert (cap.leds()["rgb"][0] == [0, 0, 255]).all()
    await stream.stop()


async def test_a_failing_sink_doesnt_end_the_feed(fake_wled, tmp_path, caplog):
    import logging

    caplog.set_level(logging.ERROR, logger="wled_conductor")
    inst = await _tree(fake_wled, tmp_path)
    stream = await inst.stream_view("columns")
    feed = stream.feeds["t0"]

    class Broken:
        def on_frame(self, ctrl, frame):
            raise RuntimeError("boom")

        def on_state(self, ctrl, state):
            raise RuntimeError("boom")

    feed._sinks.add(Broken())
    n = feed.frame_count
    await _until(lambda: feed.frame_count > n + 3)
    assert feed.running and feed.error is None
    errors = [r for r in caplog.records if "boom" in str(r.exc_info)]
    assert len(errors) == 1  # logged once, not per frame
    await stream.stop()
