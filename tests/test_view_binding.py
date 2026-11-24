"""Realtime lighting, SVG drawings, binding lines to runs, and the binder widget."""

import asyncio

import pytest

from conftest import make_json_blob
from wled_conductor.boundary_finder import BusIdentity
from wled_conductor.colors import Color
from wled_conductor.device import _dnrgb_packets
from wled_conductor.installation import Installation
from wled_conductor.live_view import Drawing, Stroke, View, ViewBinding
from wled_conductor.runs import Run

IP = "10.0.8.10"
BUSES = [{"pin": [0], "start": 0, "len": 100}, {"pin": [1], "start": 100, "len": 100}]


async def _pergola(fake_wled, tmp_path):
    """One controller, two strings: post 0-39, beam 40-99."""
    fake_wled._blobs[IP] = make_json_blob(IP, n_seg=2, seg_len=100, buses=BUSES)
    inst = await Installation.create({"p0": {"ip": IP}}, boundary_store_path=tmp_path / "b.json")
    await inst.mark_bus_bounds("p0")
    await inst.mark_uniform_boundary("p0", "post_end", 39)
    await inst.mark_uniform_boundary("p0", "beam_start", 40)
    return inst


# --- realtime ------------------------------------------------------------------


def test_dnrgb_packets_split_at_489_leds():
    packets = _dnrgb_packets([(1, 2, 3)] * 1040, 2)
    assert [len(p) for p in packets] == [4 + 3 * 489, 4 + 3 * 489, 4 + 3 * 62]
    assert [((p[2] << 8) | p[3]) for p in packets] == [0, 489, 978]
    assert {p[0] for p in packets} == {4} and {p[1] for p in packets} == {2}


async def test_send_and_release_realtime(fake_wled, tmp_path):
    inst = await _pergola(fake_wled, tmp_path)
    await inst.p0.send_realtime({0: Color(255, 0, 0), 150: (0, 9, 0)}, timeout=1.2)
    await inst.p0.release_realtime()
    sent = fake_wled._blobs[IP]["_realtime"]
    assert sent[0] == (2, {0: (255, 0, 0), 150: (0, 9, 0)}, 200)
    assert sent[1] == (0, {}, 200)
    with pytest.raises(ValueError, match="outside"):
        await inst.p0.send_realtime({200: (1, 1, 1)})


# --- SVG drawings --------------------------------------------------------------

SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 200">
  <defs><line x1="0" y1="0" x2="9" y2="9"/></defs>
  <g transform="translate(10, 5)">
    <polyline points="0,100 0,60 60,60"/>
    <line x1="100" y1="100" x2="100" y2="60" transform="scale(2)"/>
  </g>
  <path d="M 300 100 v -40 h 30 l 10 0 z"/>
  <rect x="0" y="150" width="20" height="10"/>
</svg>"""


def test_drawing_from_svg_takes_straight_pieces_with_transforms(tmp_path):
    drawing = Drawing.from_svg(SVG)
    assert drawing.lines[:3] == [
        ((10.0, -105.0), (10.0, -65.0)),
        ((10.0, -65.0), (70.0, -65.0)),
        ((210.0, -205.0), (210.0, -125.0)),
    ]
    # Path: down 40 (relative), right 30, right 10, close back to the start.
    assert drawing.lines[3:7] == [
        ((300.0, -100.0), (300.0, -60.0)),
        ((300.0, -60.0), (330.0, -60.0)),
        ((330.0, -60.0), (340.0, -60.0)),
        ((340.0, -60.0), (300.0, -100.0)),
    ]
    assert len(drawing.lines) == 7 + 4  # and the rect's four sides
    path = tmp_path / "d.svg"
    path.write_text(SVG)
    assert Drawing.from_svg(path) == drawing


def test_drawing_from_svg_straightens_curves_and_rejects_empty():
    with pytest.warns(RuntimeWarning, match="1 curve"):
        drawing = Drawing.from_svg('<svg><path d="M0 0 C 5 5 10 5 20 0"/></svg>')
    assert drawing.lines == [((0.0, 0.0), (20.0, 0.0))]
    with pytest.raises(ValueError, match="no straight lines"):
        Drawing.from_svg("<svg><circle r='4'/></svg>")
    with pytest.raises(ValueError, match="readable"):
        Drawing.from_svg("<svg><line")


def test_drawing_from_svg_handles_rotate_and_matrix():
    drawing = Drawing.from_svg(
        '<svg><g transform="matrix(1 0 0 1 5 0)"><line x1="0" y1="0" x2="10" y2="0" '
        'transform="rotate(90)"/></g></svg>'
    )
    (a, b), = drawing.lines
    assert a == pytest.approx((5.0, 0.0)) and b == pytest.approx((5.0, -10.0))


# --- binding -------------------------------------------------------------------

RUNS = [
    Run("p0", BusIdentity((0,)), "post", 0, 40, 0),
    Run("p0", BusIdentity((0,)), "beam", 40, 100, 0),
    Run("p0", BusIdentity((1,)), "post", 100, 140, 100),
]
LINES = Drawing([((0, 0), (0, 40)), ((60, 40), (0, 40)), ((100, 0), (100, 40)), ((200, 0), (200, 9))])


def test_binding_walks_runs_and_picks_line_and_end():
    b = ViewBinding(LINES, RUNS)
    assert b.current.id == "p0.pin0.post"
    assert b.pick(1, 3) == (0, 0)  # near the bottom of line 0
    assert b.pick(300, 300) is None
    assert b.bind(*b.pick(1, 3)) == Stroke("p0.pin0.post", (0, 0), (0, 40))
    # The beam's line was drawn right to left; clicking its left end flips it.
    assert b.pick(2, 41) == (1, 1)
    assert b.bind(1, 1) == Stroke("p0.pin0.beam", (0, 40), (60, 40))
    assert b.current.id == "p0.pin1.post"
    assert b.free_lines == [2, 3]


def test_binding_skip_undo_problems_and_view():
    b = ViewBinding(LINES, RUNS)
    b.bind(0)
    b.skip()
    assert b.current.id == "p0.pin1.post"
    assert b.undo() == "p0.pin0.beam"
    assert b.current.id == "p0.pin0.beam"
    b.bind(1, 1)
    b.skip()
    assert b.current is None
    assert b.problems() == ["skipped, so not in the view: ['p0.pin1.post']", "lines with no run: [2, 3]"]
    assert b.view() == View([Stroke("p0.pin0.post", (0, 0), (0, 40)), Stroke("p0.pin0.beam", (0, 40), (60, 40))])
    for bad in (lambda: b.bind(2), b.skip):
        with pytest.raises(ValueError, match="every run"):
            bad()
    assert b.undo() and b.undo() and b.undo() and b.undo() is None and b.undo() is None


def test_binding_refuses_a_taken_line_or_bad_end():
    b = ViewBinding(LINES, RUNS)
    b.bind(0)
    with pytest.raises(ValueError, match="line 0"):
        b.bind(0)
    with pytest.raises(ValueError, match="start_end"):
        b.bind(1, 2)


# --- the widget ----------------------------------------------------------------


class _Click:
    def __init__(self, ax, x, y):
        self.inaxes, self.xdata, self.ydata = ax, x, y


async def test_bind_view_widget_chases_binds_and_saves(fake_wled, tmp_path):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _pergola(fake_wled, tmp_path)
    inst.save_cfg("pergola", directory=tmp_path)
    drawing = Drawing([((0, 0), (0, 40)), ((0, 40), (60, 40)), ((100, 0), (100, 40)), ((100, 40), (160, 40))])
    binder = await inst.bind_view("street", drawing, chase_hz=200)
    await asyncio.sleep(0.02)
    frames = fake_wled._blobs[IP]["_realtime"]
    assert frames and set(frames[-1][1]) <= set(range(0, 40)) and frames[-1][0] == 2

    binder._on_click(_Click(binder.ax, 1, 2))  # post, from the bottom
    binder._on_click(_Click(binder.ax, 500, 500))  # nowhere
    assert "no free line" in binder.message
    binder.line_pick.value = 1
    binder._bind_picked(0)  # beam, by number
    await asyncio.sleep(0.02)
    assert set(fake_wled._blobs[IP]["_realtime"][-1][1]) <= set(range(100, 140))
    binder.skip_button.click()
    binder.undo_button.click()
    binder._on_click(_Click(binder.ax, 100, 1))
    binder._on_click(_Click(binder.ax, 101, 41))
    assert binder.binding.current is None
    await asyncio.sleep(0.02)
    assert fake_wled._blobs[IP]["_realtime"][-1][0] == 0  # handed back

    binder.save_button.click()
    assert [s.run for s in inst.cfg.views["street"].strokes] == [
        "p0.pin0.post", "p0.pin0.beam", "p0.pin1.post", "p0.pin1.beam",
    ]
    assert '"street"' in inst.cfg.path.read_text()
    assert "Bind: starts at ●" == binder.bind_first.description
    plt.close("all")


async def test_bind_view_refuses_an_existing_view_and_stop_releases(fake_wled, tmp_path):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _pergola(fake_wled, tmp_path)
    await inst.generate_view("street")
    with pytest.raises(ValueError, match="overwrite"):
        await inst.bind_view("street", LINES)
    binder = await inst.bind_view("street", LINES, overwrite=True, chase_hz=200)
    await asyncio.sleep(0.02)
    await binder.stop()
    sent = fake_wled._blobs[IP]["_realtime"]
    assert sent[-1][0] == 0
    n = len(sent)
    await asyncio.sleep(0.02)
    assert len(sent) == n  # no more chase frames
    plt.close("all")


IP2 = "10.0.8.11"


async def _two_pergolas(fake_wled, tmp_path):
    """Two controllers, each two strings of post 0-39, beam 40-99."""
    for ip in (IP, IP2):
        fake_wled._blobs[ip] = make_json_blob(ip, n_seg=2, seg_len=100, buses=BUSES)
    inst = await Installation.create(
        {"p0": {"ip": IP}, "p1": {"ip": IP2}}, boundary_store_path=tmp_path / "b.json"
    )
    for name in ("p0", "p1"):
        await inst.mark_bus_bounds(name)
        await inst.mark_uniform_boundary(name, "post_end", 39)
        await inst.mark_uniform_boundary(name, "beam_start", 40)
    return inst


async def test_a_second_bind_view_stops_the_first_and_releases_its_controller(fake_wled, tmp_path, caplog):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _two_pergolas(fake_wled, tmp_path)
    first = await inst.bind_view("a", LINES, ctrl_name="p0", chase_hz=200)
    await asyncio.sleep(0.02)
    p0 = fake_wled._blobs[IP]["_realtime"]
    assert p0 and p0[-1][0] == 2  # chasing p0

    caplog.set_level("INFO", logger="wled_conductor")
    second = await inst.bind_view("b", LINES, ctrl_name="p1", chase_hz=200)
    assert p0[-1][0] == 0  # p0 handed back before the new binder started
    assert "closed the previous binder (view 'a')" in caplog.text
    n = len(p0)
    await asyncio.sleep(0.03)
    assert len(p0) == n  # and the first binder sent nothing more
    assert fake_wled._blobs[IP2]["_realtime"][-1][0] == 2  # the second one chases p1
    assert "replaced" in first.message
    assert first.stop_button.disabled and first.bind_first.disabled
    # A click on the discarded widget doesn't bring its chase back.
    first._on_click(_Click(first.ax, 1, 2))
    await asyncio.sleep(0.02)
    assert len(p0) == n
    await second.stop()
    plt.close("all")


async def test_idle_chase_stops_and_the_toggle_lights_the_run_again(fake_wled, tmp_path):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _pergola(fake_wled, tmp_path)
    binder = await inst.bind_view("street", LINES, chase_hz=200, idle_stop=0.1)
    sent = fake_wled._blobs[IP].setdefault("_realtime", [])
    await asyncio.sleep(0.25)
    assert sent[-1][0] == 0  # released after the idle period
    n = len(sent)
    await asyncio.sleep(0.03)
    assert len(sent) == n
    assert "idle" in binder.message
    assert binder.stop_button.description == "Light run"

    binder.stop_button.click()  # light the run again
    await asyncio.sleep(0.03)
    assert sent[-1][0] == 2 and set(sent[-1][1]) <= set(range(0, 40))
    assert binder.stop_button.description == "Stop lights"

    binder.stop_button.click()  # and stop it by hand
    await asyncio.sleep(0.03)
    assert sent[-1][0] == 0
    n = len(sent)
    await asyncio.sleep(0.03)
    assert len(sent) == n
    assert binder.stop_button.description == "Light run"
    plt.close("all")


async def test_binding_a_run_restarts_the_idle_period(fake_wled, tmp_path):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    inst = await _pergola(fake_wled, tmp_path)
    binder = await inst.bind_view("street", LINES, chase_hz=200, idle_stop=0.3)
    sent = fake_wled._blobs[IP].setdefault("_realtime", [])
    await asyncio.sleep(0.2)
    binder._on_click(_Click(binder.ax, 1, 2))  # bind the first post
    await asyncio.sleep(0.2)
    assert sent[-1][0] == 2  # 0.4 s since the start, 0.2 s since the bind: still lit
    await binder.stop()
    plt.close("all")
