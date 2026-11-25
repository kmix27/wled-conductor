"""Binding a drawing from the browser page: the server's endpoints and messages.

As in test_view_server.py, a fake two-controller tree is served on
127.0.0.1 and aiohttp clients stand in for tabs. The tree has eight
runs (each of t0's and t1's two strings is a trunk then a branch), and
the drawing has one vertical line per run, line i at x = 20 i.
"""

import asyncio
import json
import warnings

import pytest

from test_view_server import IPS, _next, _origin, _serve, _tree, _until, http  # noqa: F401

RUNS = [f"{c}.pin{p}.{s}" for c in ("t0", "t1") for p in (0, 1) for s in ("trunk", "branch")]
# SVG's y points down; Drawing.from_svg() flips it, so line i runs (20i, 0) -> (20i, 40).
SVG = "<svg xmlns='http://www.w3.org/2000/svg'>" + "".join(
    f"<line x1='{20 * i}' y1='0' x2='{20 * i}' y2='-40'/>" for i in range(8)
) + "</svg>"


def _realtime(fake_wled, ctrl="t0"):
    return fake_wled._blobs[IPS[ctrl]].setdefault("_realtime", [])


async def _post(http, server, path, body=None, **kw):
    headers = kw.pop("headers", _origin(server))
    async with http.post(server.url + path, json=body or {}, headers=headers, **kw) as resp:
        try:
            data = await resp.json()
        except Exception:
            data = await resp.text()
        return resp.status, data


async def _both(ws, binding=lambda m: True, view=lambda m: True, timeout=2.0):
    """Return the next binding and view messages matching each test, in either order."""
    import aiohttp

    found = {}
    deadline = asyncio.get_running_loop().time() + timeout
    while len(found) < 2:
        left = deadline - asyncio.get_running_loop().time()
        assert left > 0, f"never got both; have {sorted(found)}"
        msg = await ws.receive(timeout=left)
        if msg.type != aiohttp.WSMsgType.TEXT:
            continue
        data = json.loads(msg.data)
        test = {"binding": binding, "view": view}.get(data["type"])
        if test is not None and data["type"] not in found and test(data):
            found[data["type"]] = data
    return found["binding"], found["view"]


async def _start(http, server, name="trial", **body):
    body = {"name": name, "svg": SVG, **body}
    return await _post(http, server, "/bind", body)


# --- starting -----------------------------------------------------------------------


async def test_binding_starts_from_the_page_and_every_tab_sees_it(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    tabs = [await http.ws_connect(server.url + "/ws", headers=_origin(server)) for _ in range(2)]
    for ws in tabs:
        idle = await _next(ws, "binding")
        assert idle == {"type": "binding", "active": False}
        await _next(ws, "view")

    status, data = await _start(http, server)
    assert status == 200, data
    assert data["binding"]["current"]["run"] == "t0.pin0.trunk"
    for ws in tabs:
        b, v = await _both(ws, lambda m: m["active"], lambda m: m["view"] == "trial")
        assert (b["name"], b["step"], b["done"], b["runs"]) == ("trial", 0, 0, 8)
        assert b["lines"][3] == [[60, 0], [60, 40]]
        assert b["current"] == {
            "run": "t0.pin0.trunk", "ctrl": 0, "start": 0, "stop": 40, "len": 40, "number": 1, "stem": "trunk",
        }
        assert b["bound"] == [] and b["lit"] and not b["paused"]
        # The page now shows the binding: nothing bound yet, fitted to the drawing.
        assert v["strokes"] == [] and [c["name"] for c in v["controllers"]] == ["t0", "t1"]
        (lx, ly), (hx, hy) = v["bounds"]
        assert lx < 0 < 140 < hx and ly < 0 < 40 < hy
    await _until(lambda: _realtime(fake_wled))
    assert set(_realtime(fake_wled)[-1][1]) <= set(range(0, 40))  # t0's first trunk chases
    assert inst._binder is server.binder
    await server.stop()


async def test_clicks_bind_from_any_tab_and_a_stale_click_is_refused(fake_wled, tmp_path, http, caplog):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _start(http, server)
    caplog.set_level("INFO", logger="wled_conductor")

    status, data = await _post(http, server, "/bind/click", {"x": 1, "y": 2, "step": 0})
    assert status == 200, data
    assert data["bound"] == {"run": "t0.pin0.trunk", "line": 0, "start_end": 0}
    assert data["binding"]["step"] == 1 and data["binding"]["current"]["run"] == "t0.pin0.branch"
    b, v = await _both(ws, lambda m: m.get("step") == 1, lambda m: len(m["strokes"]) == 1)
    assert b["bound"] == [{"line": 0, "run": "t0.pin0.trunk", "start_end": 0}]
    assert v["strokes"] == [{"run": "t0.pin0.trunk", "start": [0, 0], "end": [0, 40]}]
    assert "t0.pin0.trunk -> line 0" in caplog.text

    # A second tab clicked first: this click was made on step 0, so it's refused.
    status, data = await _post(http, server, "/bind/click", {"x": 21, "y": 39, "step": 0})
    assert status == 409 and data["stale"] and "changed" in data["error"]
    assert data["binding"]["step"] == 1
    status, data = await _post(http, server, "/bind/click", {"x": 500, "y": 500, "step": 1})
    assert status == 422 and "no free line" in data["error"]
    # By number, from the line's other end.
    status, data = await _post(http, server, "/bind/line", {"line": 1, "start_end": 1, "step": 1})
    assert status == 200 and data["bound"] == {"run": "t0.pin0.branch", "line": 1, "start_end": 1}
    status, data = await _post(http, server, "/bind/line", {"line": 1, "start_end": 0, "step": 2})
    assert status == 422 and "line 1" in data["error"]
    await server.stop()


async def test_skip_undo_and_the_lights(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    await _start(http, server)
    status, data = await _post(http, server, "/bind/skip", {"step": 0})
    assert status == 200 and data["binding"]["skipped"] == ["t0.pin0.trunk"]
    status, data = await _post(http, server, "/bind/undo", {"step": 1})
    assert status == 200 and data["undone"] == "t0.pin0.trunk" and data["binding"]["skipped"] == []

    sent = _realtime(fake_wled)
    status, data = await _post(http, server, "/bind/lights", {"on": False})
    assert status == 200 and data["binding"]["paused"]
    await _until(lambda: sent and sent[-1][0] == 0)  # handed back
    status, data = await _post(http, server, "/bind/lights", {"on": True})
    assert status == 200 and not data["binding"]["paused"]
    await _until(lambda: sent[-1][0] == 2)
    status, data = await _post(http, server, "/bind/undo", {"step": "1"})
    assert status == 400  # a step that isn't a number
    await server.stop()
    assert sent[-1][0] == 0  # stopping the server releases the lights
    assert server.binder is None and inst._binder is None


async def test_save_then_end_watches_the_saved_view(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    inst.save_cfg("tree", directory=tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _next(ws, "binding")  # not binding yet
    await _start(http, server)
    for i in range(8):
        status, data = await _post(http, server, "/bind/click", {"x": 20 * i, "y": 1, "step": i})
        assert status == 200, data
    assert data["binding"]["current"] is None and not data["binding"]["lit"]
    status, data = await _post(http, server, "/bind/save")
    assert status == 200 and str(inst.cfg.path) in data["message"]
    assert [s.run for s in inst.cfg.views["trial"].strokes] == RUNS
    assert '"trial"' in inst.cfg.path.read_text()
    assert data["binding"]["saved"]

    status, data = await _post(http, server, "/bind/end")
    assert status == 200
    _, v = await _both(ws, lambda m: not m["active"], lambda m: m["view"] == "trial" and len(m["strokes"]) == 8)
    assert len(v["strokes"]) == 8 and server.name == "trial"
    assert server.binder is None and inst._binder is None
    status, data = await _post(http, server, "/bind/skip", {"step": 8})
    assert status == 409 and "not binding" in data["error"]
    await server.stop()


async def test_ending_without_saving_goes_back_and_writes_nothing(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    inst.save_cfg("tree", directory=tmp_path)
    before = inst.cfg.path.read_text()
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _next(ws, "binding")  # not binding yet
    await _start(http, server)
    await _post(http, server, "/bind/click", {"x": 1, "y": 2, "step": 0})
    await _next(ws, "binding", where=lambda m: m.get("step") == 1)
    sent = _realtime(fake_wled)
    await _post(http, server, "/bind/end")
    await _both(ws, lambda m: not m["active"], lambda m: m["view"] == "columns")
    assert "trial" not in inst.cfg.views and inst.cfg.path.read_text() == before
    await _until(lambda: sent[-1][0] == 0)
    # The feeds stayed open throughout: one socket per controller.
    assert len(fake_wled._blobs[IPS["t0"]]["_live_sockets"]) == 1
    await server.stop()


async def test_a_new_binding_replaces_the_old_one(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    await _start(http, server, "first")
    first = server.binder
    status, data = await _start(http, server, "second", ctrl="t1")
    assert status == 200 and data["binding"]["name"] == "second"
    assert first.closed and server.binder is not first and inst._binder is server.binder
    assert data["binding"]["current"]["run"] == "t1.pin0.trunk" and data["binding"]["runs"] == 4
    await server.stop()


# --- refusals ---------------------------------------------------------------------


async def test_bad_starts_are_refused(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    secret = tmp_path / "lines.svg"
    secret.write_text(SVG)
    for body, code, words in [
        ({"name": "trial", "svg": str(secret)}, 400, "SVG text"),  # never read as a path
        ({"name": "trial", "svg": "<svg><circle r='3'/></svg>"}, 400, "no straight lines"),
        ({"name": "trial"}, 400, "svg"),
        ({"name": "  ", "svg": SVG}, 400, "name"),
        ({"name": "columns", "svg": SVG}, 409, "overwrite"),
        ({"name": "trial", "svg": SVG, "ctrl": "t9"}, 404, "t9"),
        ({"name": "trial", "lines": [[[0, 0], [0, "x"]]]}, 400, "lines"),
    ]:
        status, data = await _post(http, server, "/bind", body)
        assert status == code and words in data["error"], (body, status, data)
    assert server.binder is None and not _realtime(fake_wled)
    status, data = await _post(http, server, "/bind", {"name": "columns", "svg": SVG, "overwrite": True})
    assert status == 200
    status, _ = await _post(http, server, "/bind", {"name": "x", "svg": SVG}, headers={"Origin": "http://evil.example"})
    assert status == 403
    await server.stop()


async def test_lines_can_be_sent_instead_of_svg(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    lines = [[[20 * i, 0], [20 * i, 40]] for i in range(8)]
    status, data = await _post(http, server, "/bind", {"name": "trial", "lines": lines})
    assert status == 200 and data["binding"]["lines"] == lines
    await server.stop()


async def test_recording_and_binding_exclude_each_other(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    status, _ = await _post(http, server, "/recording", {"label": "x"})
    assert status == 200
    status, data = await _start(http, server)
    assert status == 409 and "recording" in data["error"]
    await _post(http, server, "/recording/stop")
    status, _ = await _start(http, server)
    assert status == 200
    status, data = await _post(http, server, "/recording", {"label": "y"})
    assert status == 409 and "binding" in data["error"]
    await server.stop()


async def test_curves_are_reported_and_logged_not_warned(fake_wled, tmp_path, http, caplog):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    svg = SVG.replace("</svg>", "<path d='M0 0 C 5 5 10 5 20 0'/></svg>")
    caplog.set_level("INFO", logger="wled_conductor")
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a warning escaping the handler would be a 500
        status, data = await _start(http, server, svg=svg)
    assert status == 200 and any("curve" in w for w in data["warnings"])
    assert any(r.levelname == "WARNING" and "curve" in r.getMessage() for r in caplog.records)
    await server.stop()


async def test_the_binding_message_survives_a_reconnect(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    await _start(http, server)
    await _post(http, server, "/bind/click", {"x": 1, "y": 2, "step": 0})
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    b, v = await _both(ws)
    assert b["active"] and b["step"] == 1
    assert v["view"] == "trial" and len(v["strokes"]) == 1
    await server.stop()


# --- bind_view(): the page by default ---------------------------------------------


async def test_bind_view_binds_in_the_running_page(fake_wled, tmp_path, http):
    from wled_conductor.live_view import Drawing
    from wled_conductor.view_binder import ViewBinder

    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _next(ws, "binding")
    binder = await inst.bind_view("trial", Drawing.from_svg(SVG), open_browser=False)
    assert isinstance(binder, ViewBinder) and server.binder is binder and inst._server is server
    assert binder.url == server.url and server.url in binder._repr_html_()
    b, v = await _both(ws, lambda m: m["active"], lambda m: m["view"] == "trial")
    assert b["current"]["run"] == "t0.pin0.trunk"
    binder.bind(0)  # from the notebook: the page follows
    await _next(ws, "binding", where=lambda m: m.get("step") == 1)
    await server.stop()


async def test_bind_view_starts_a_page_when_none_is_running(fake_wled, tmp_path, http):
    from wled_conductor.live_view import Drawing

    inst = await _tree(fake_wled, tmp_path)
    inst.cfg.views.clear()  # nothing to watch: the page only binds
    binder = await inst.bind_view("trial", Drawing.from_svg(SVG), open_browser=False)
    server = inst._server
    assert server is not None and server.running and server.binder is binder
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    b, v = await _both(ws)
    assert b["active"] and v["view"] == "trial"
    async with http.get(server.url) as resp:
        assert resp.status == 200
    status, _ = await _post(http, server, "/bind/end")
    assert status == 200
    # Nothing was saved and there's no view to go back to: an empty page.
    _, v = await _both(ws, lambda m: not m["active"], lambda m: m["view"] != "trial")
    assert v["strokes"] == [] and v["controllers"] == []
    await server.stop()


async def test_bind_view_widget_true_is_the_notebook_widget(fake_wled, tmp_path):
    pytest.importorskip("ipywidgets")
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt
    from wled_conductor.live_view import Drawing
    from wled_conductor.view_binder import BinderWidget

    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    page = await inst.bind_view("trial", Drawing.from_svg(SVG), open_browser=False)
    widget = await inst.bind_view("trial", Drawing.from_svg(SVG), widget=True, chase_hz=200)
    assert isinstance(widget, BinderWidget) and page.closed
    await _until(lambda: server.binder is None)  # the page went back to watching
    assert server.name == "columns"
    await widget.stop()
    await server.stop()
    plt.close("all")


# --- one run lighting two lines: the cut cursor and a split ------------------------


async def test_a_run_is_split_from_the_page_and_saved_with_the_view(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    inst.save_cfg("tree", directory=tmp_path)
    store = (tmp_path / "b.json").read_text()
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    svg = SVG.replace("</svg>", "<line x1='200' y1='0' x2='200' y2='-40'/></svg>")
    await _start(http, server, svg=svg)

    status, data = await _post(http, server, "/bind/cursor", {"index": 25})
    assert status == 200 and data["binding"]["cut"] == 25 and data["binding"]["step"] == 0
    status, data = await _post(http, server, "/bind/cursor", {"index": 40})
    assert status == 422 and "inside" in data["error"]
    status, data = await _post(http, server, "/bind/split", {"index": 25, "first": "trunk", "second": "fork", "step": 0})
    assert status == 200, data
    b = data["binding"]
    assert b["runs"] == 9 and b["cut"] is None and b["step"] == 1
    assert b["current"] == {"run": "t0.pin0.trunk", "ctrl": 0, "start": 0, "stop": 25, "len": 25, "number": 1, "stem": "trunk"}
    _, v = await _both(ws, lambda m: m.get("step") == 1, lambda m: "t0.pin0.fork" in m["runs"])
    assert v["runs"]["t0.pin0.fork"] == {"ctrl": 0, "start": 25, "stop": 40}
    assert (tmp_path / "b.json").read_text() == store

    for bad, words in [({"index": 10, "first": "trunk", "second": "branch", "step": 1}, "branch"),
                       ({"index": 10, "first": "a", "second": "b"}, "step")]:
        status, data = await _post(http, server, "/bind/split", bad)
        assert status in (400, 422) and words in data["error"]
    for i in range(9):
        x = 20 * i if i < 8 else 200  # the extra line
        status, data = await _post(http, server, "/bind/click", {"x": x, "y": 1, "step": 1 + i})
        assert status == 200, data
    status, data = await _post(http, server, "/bind/save")
    assert status == 200 and "columns" in data["message"]  # the tree's other view binds the old trunk
    assert "t0.pin0.fork" in [r.id for r in await inst.runs("t0")]
    await server.stop()
