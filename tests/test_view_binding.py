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
    binder = await inst.bind_view("street", drawing, chase_hz=200, widget=True)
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
        await inst.bind_view("street", LINES, widget=True)
    binder = await inst.bind_view("street", LINES, overwrite=True, chase_hz=200, widget=True)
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
    first = await inst.bind_view("a", LINES, ctrl_name="p0", chase_hz=200, widget=True)
    await asyncio.sleep(0.02)
    p0 = fake_wled._blobs[IP]["_realtime"]
    assert p0 and p0[-1][0] == 2  # chasing p0

    caplog.set_level("INFO", logger="wled_conductor")
    second = await inst.bind_view("b", LINES, ctrl_name="p1", chase_hz=200, widget=True)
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
    binder = await inst.bind_view("street", LINES, chase_hz=200, idle_stop=0.1, widget=True)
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
    binder = await inst.bind_view("street", LINES, chase_hz=200, idle_stop=0.3, widget=True)
    sent = fake_wled._blobs[IP].setdefault("_realtime", [])
    await asyncio.sleep(0.2)
    binder._on_click(_Click(binder.ax, 1, 2))  # bind the first post
    await asyncio.sleep(0.2)
    assert sent[-1][0] == 2  # 0.4 s since the start, 0.2 s since the bind: still lit
    await binder.stop()
    plt.close("all")


# --- the binder, with no UI ------------------------------------------------------


async def _binder(inst, name="street", drawing=LINES, **kw):
    from wled_conductor.view_binder import ViewBinder

    kw.setdefault("chase_hz", 200)
    return ViewBinder(inst, name, drawing, await inst.runs(), **kw)


async def test_the_binder_chases_and_binds_without_ipywidgets(fake_wled, tmp_path, monkeypatch):
    import sys

    # Neither the binder nor bind_view(widget=False) may import the widget stack.
    monkeypatch.setitem(sys.modules, "ipywidgets", None)
    inst = await _pergola(fake_wled, tmp_path)
    binder = await _binder(inst)
    sent = fake_wled._blobs[IP].setdefault("_realtime", [])
    await asyncio.sleep(0.02)
    assert sent and sent[-1][0] == 2 and set(sent[-1][1]) <= set(range(0, 40))
    assert binder.lit

    assert binder.click(1, 3) == ("p0.pin0.post", 0, 0)
    with pytest.raises(ValueError, match="no free line"):
        binder.click(500, 500)
    binder.bind(1, 1)
    await asyncio.sleep(0.02)
    assert set(sent[-1][1]) <= set(range(100, 140))  # the chase moved on with no restart
    binder.skip()
    binder.skip()
    assert binder.binding.current is None
    await asyncio.sleep(0.02)
    assert sent[-1][0] == 0 and not binder.lit  # handed back once every run is done
    assert "every run is bound or skipped" in binder.message
    await binder.close()


async def test_every_change_tells_the_listeners_and_moves_the_step(fake_wled, tmp_path):
    inst = await _pergola(fake_wled, tmp_path)
    binder = await _binder(inst)
    seen = []
    binder.add_listener(lambda b: seen.append((b.step, b.binding.current and b.binding.current.id)))
    assert binder.step == 0
    binder.bind(0)
    binder.skip()
    binder.undo()
    assert [s for s, _ in seen] == [1, 2, 3]
    assert seen[-1] == (3, "p0.pin0.beam")
    n = len(seen)
    with pytest.raises(ValueError):
        binder.bind(0)  # taken: refused, nothing changes
    assert binder.step == 3 and len(seen) == n
    await binder.close()


async def test_an_action_made_on_an_old_step_is_refused(fake_wled, tmp_path):
    from wled_conductor.view_binder import BindingChanged

    inst = await _pergola(fake_wled, tmp_path)
    binder = await _binder(inst)
    step = binder.step
    binder.bind(0)  # another tab got there first
    for stale in (
        lambda: binder.click(2, 41, step=step),
        lambda: binder.bind(1, 1, step=step),
        lambda: binder.skip(step=step),
        lambda: binder.undo(step=step),
    ):
        with pytest.raises(BindingChanged, match="changed"):
            stale()
    assert binder.binding.current.id == "p0.pin0.beam" and binder.step == step + 1
    assert binder.click(2, 41, step=binder.step) == ("p0.pin0.beam", 1, 1)
    await binder.close()


async def test_stop_resume_idle_and_close(fake_wled, tmp_path):
    inst = await _pergola(fake_wled, tmp_path)
    binder = await _binder(inst, idle_stop=0.1)
    sent = fake_wled._blobs[IP].setdefault("_realtime", [])
    await asyncio.sleep(0.25)
    assert sent[-1][0] == 0 and binder.paused and not binder.lit
    assert "idle" in binder.message
    binder.resume()
    await asyncio.sleep(0.03)
    assert sent[-1][0] == 2 and binder.lit
    await binder.stop()
    assert sent[-1][0] == 0 and binder.paused
    await binder.close("replaced")
    assert binder.closed and "replaced" in binder.message
    with pytest.raises(ValueError, match="closed"):
        binder.bind(0)
    binder.resume()
    n = len(sent)
    await asyncio.sleep(0.03)
    assert len(sent) == n  # a closed binder lights nothing


async def test_a_chase_that_fails_is_logged_and_shown(fake_wled, tmp_path, monkeypatch, caplog):
    inst = await _pergola(fake_wled, tmp_path)

    async def broken(self, packets):
        raise OSError("network is unreachable")

    monkeypatch.setattr("wled_conductor.device.Device._send_udp", broken)
    caplog.set_level("INFO", logger="wled_conductor")
    binder = await _binder(inst)
    await asyncio.sleep(0.03)
    assert not binder.lit and "network is unreachable" in binder.message
    assert any(r.levelname == "ERROR" and "lighting" in r.getMessage() for r in caplog.records)
    await binder.close()


async def test_save_writes_the_view_and_says_where(fake_wled, tmp_path, caplog):
    inst = await _pergola(fake_wled, tmp_path)
    inst.save_cfg("pergola", directory=tmp_path)
    binder = await _binder(inst)
    binder.bind(0)
    caplog.set_level("INFO", logger="wled_conductor")
    text = binder.save()
    assert [s.run for s in inst.cfg.views["street"].strokes] == ["p0.pin0.post"]
    assert str(inst.cfg.path) in text and "not bound yet" in text
    assert text == binder.message
    assert "saved view 'street'" in caplog.text
    await binder.close()


async def test_bind_view_keeps_the_binder_and_the_widget_wraps_it(fake_wled, tmp_path):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt
    from wled_conductor.view_binder import BinderWidget, ViewBinder

    inst = await _pergola(fake_wled, tmp_path)
    widget = await inst.bind_view("street", LINES, chase_hz=200, widget=True)
    assert isinstance(widget, BinderWidget) and isinstance(inst._binder, ViewBinder)
    assert widget.binder is inst._binder and widget.binding is inst._binder.binding
    inst._binder.bind(0)  # a change made elsewhere shows in the widget
    assert widget.line_pick.options == ((("1", 1)), ("2", 2), ("3", 3))
    await widget.stop()
    plt.close("all")


# --- a slower chase -----------------------------------------------------------------


def test_the_chase_is_slow_enough_on_a_short_run_and_marks_its_start():
    from wled_conductor.view_binder import CHASE_PASS, _START, _chase_colors

    short = Run("p0", BusIdentity((0,)), "x", 100, 110, 100)
    hz = 12.0
    frames = [_chase_colors(short, k / hz) for k in range(int(4 * hz))]
    assert all(f[100] == _START for f in frames)  # the first LED always shows where the run starts
    heads = [max((i for i, c in f.items() if c == (255, 255, 255)), default=None) for f in frames]
    # Every LED gets the head for at least two frames in a row: no blink-and-gone.
    runs_of = {}
    for h in heads:
        if h is not None:
            runs_of[h] = runs_of.get(h, 0) + 1
    assert set(range(101, 110)) <= set(runs_of) and min(runs_of.values()) >= 2
    long = Run("p0", BusIdentity((0,)), "y", 0, 400, 0)
    lit = [max(i for i, c in _chase_colors(long, t).items() if c == (255, 255, 255)) for t in (0.1, 1.0, 2.0)]
    assert lit[0] < lit[1] < lit[2]  # still a moving head on a long run
    assert CHASE_PASS >= 2.5


# --- splitting a run that lights two lines -----------------------------------------


async def test_split_holds_new_boundaries_until_save(fake_wled, tmp_path, caplog):
    inst = await _pergola(fake_wled, tmp_path)
    inst.save_cfg("pergola", directory=tmp_path)
    await inst.generate_view("columns")
    store = (tmp_path / "b.json").read_text()
    binder = await _binder(inst, drawing=Drawing(LINES.lines + [((300, 0), (300, 9))]))
    caplog.set_level("INFO", logger="wled_conductor")
    binder.split(20, "post", "post_top", step=0)
    assert binder.step == 1
    assert [r.id for r in binder.binding.runs][:3] == ["p0.pin0.post", "p0.pin0.post_top", "p0.pin0.beam"]
    assert (binder.binding.current.start, binder.binding.current.stop) == (0, 20)
    assert (tmp_path / "b.json").read_text() == store  # nothing written yet
    assert [r.id for r in await inst.runs("p0")][0:2] == ["p0.pin0.post", "p0.pin0.beam"]
    assert "split p0.pin0.post at LED 20" in caplog.text

    binder.bind(0)
    binder.bind(4)
    text = binder.save()
    ids = [r.id for r in await inst.runs("p0")]
    assert ids[:3] == ["p0.pin0.post", "p0.pin0.post_top", "p0.pin0.beam"]
    assert [s.run for s in inst.cfg.views["street"].strokes] == ["p0.pin0.post", "p0.pin0.post_top"]
    # Another view binds the run that was split: the save says so.
    assert "columns" in text and "p0.pin0.post" in text
    await binder.close()


async def test_split_refusals(fake_wled, tmp_path):
    from wled_conductor.view_binder import BindingChanged

    inst = await _pergola(fake_wled, tmp_path)
    binder = await _binder(inst)
    for index, left, right, words in [
        (0, "a", "b", "inside"),
        (40, "a", "b", "inside"),
        (20, "post", "beam", "beam"),  # beam's labels are this bus's already
        (20, "post", "post", "differ"),
        (20, "po st", "b", "name"),
        (20, "unnamed", "b", "name"),
    ]:
        with pytest.raises(ValueError, match=words):
            binder.split(index, left, right)
    with pytest.raises(BindingChanged):
        binder.split(20, "a", "b", step=5)
    assert binder.step == 0 and len(binder.binding.runs) == 4
    await binder.close()


async def test_undo_takes_back_a_split_but_not_once_saved(fake_wled, tmp_path):
    inst = await _pergola(fake_wled, tmp_path)
    binder = await _binder(inst)
    binder.split(20, "post", "post_top")
    binder.bind(0)
    assert binder.undo() == "p0.pin0.post"
    assert binder.undo() == "p0.pin0.post"  # the split: the run is whole again
    assert [r.id for r in binder.binding.runs][:2] == ["p0.pin0.post", "p0.pin0.beam"]
    assert binder.binding.current.stop == 40
    binder.split(30, "post", "post_top")
    binder.save()
    with pytest.raises(ValueError, match="saved"):
        binder.undo()
    await binder.close()


async def test_the_cut_cursor_lights_the_two_pieces(fake_wled, tmp_path):
    from wled_conductor.view_binder import _CUT_A, _CUT_B

    inst = await _pergola(fake_wled, tmp_path)
    binder = await _binder(inst)
    sent = fake_wled._blobs[IP].setdefault("_realtime", [])
    binder.show_cut(25)
    await asyncio.sleep(0.03)
    lit = sent[-1][1]
    assert {lit[i] for i in range(0, 24)} == {_CUT_A} and {lit[i] for i in range(26, 40)} == {_CUT_B}
    assert binder.cut == 25
    with pytest.raises(ValueError, match="inside"):
        binder.show_cut(40)
    binder.show_cut(None)
    await asyncio.sleep(0.03)
    assert binder.cut is None and _CUT_A not in sent[-1][1].values()
    binder.show_cut(25)
    binder.split(25, "post", "post_top")
    assert binder.cut is None  # a change to the binding ends the cursor
    await binder.close()
