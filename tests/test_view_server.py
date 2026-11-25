"""The browser live view's server: routes, wire format, fan-out, Origin checks.

Each test serves a fake two-controller installation on 127.0.0.1 (a
free port) and talks to it with an aiohttp client, as a browser tab
would; the controllers' live feeds are the conftest fakes.
"""

import asyncio
import json
import logging

import aiohttp
import numpy as np
import pytest

from conftest import make_json_blob
from wled_conductor.installation import Installation
from wled_conductor.live_view import _plot_bounds, _view_positions
from wled_conductor.models import Segment

IPS = {"t0": "10.0.9.10", "t1": "10.0.9.11"}
BUSES = [{"pin": [0], "start": 0, "len": 130}, {"pin": [1], "start": 130, "len": 130}]


async def _tree(fake_wled, tmp_path, **blob_extra):
    cfg = {}
    for ctrl, ip in IPS.items():
        blob = make_json_blob(ip, n_seg=2, seg_len=130, buses=BUSES)
        blob.update(blob_extra)
        fake_wled._blobs[ip] = blob
        cfg[ctrl] = {
            "ip": ip,
            "named_segments": {
                "string": [
                    (f"{ctrl}_s0", Segment(id=0, start=0, stop=130)),
                    (f"{ctrl}_s1", Segment(id=1, start=130, stop=260)),
                ]
            },
        }
    from wled_conductor.config import InstallationConfig

    cfg = InstallationConfig.from_dict(cfg)
    cfg.name = "tree"
    inst = await Installation.create(cfg, boundary_store_path=tmp_path / "b.json")
    for ctrl in IPS:
        await inst.mark_bus_bounds(ctrl)
        await inst.mark_uniform_boundary(ctrl, "trunk_end", 39)
        await inst.mark_uniform_boundary(ctrl, "branch_start", 40)
    await inst.set_layout("string").sync()
    await inst.generate_view()
    return inst


def _sockets(fake_wled, ctrl="t0"):
    return fake_wled._blobs[IPS[ctrl]].get("_live_sockets", [])


async def _until(cond, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        assert asyncio.get_running_loop().time() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


async def _next(ws, kind="view", timeout=2.0, where=lambda m: True):
    """Return the next message of a kind: "frame" (decoded), or a JSON type."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        left = deadline - asyncio.get_running_loop().time()
        assert left > 0, f"no {kind!r} message"
        msg = await ws.receive(timeout=left)
        if msg.type == aiohttp.WSMsgType.BINARY:
            if kind == "frame":
                frame = _decode(msg.data)
                if where(frame):
                    return frame
            continue
        if msg.type == aiohttp.WSMsgType.TEXT:
            data = json.loads(msg.data)
            if data["type"] == kind and where(data):
                return data
            continue
        if kind == "close":
            return msg
        raise AssertionError(f"socket ended ({msg.type}) waiting for {kind!r}")


def _decode(data: bytes) -> dict:
    """Decode a frame message: b"F", controller index, stride (2 bytes), RGB."""
    assert data[:1] == b"F"
    rgb = np.frombuffer(data[4:], dtype=np.uint8).reshape(-1, 3)
    return {"ctrl": data[1], "stride": int.from_bytes(data[2:4], "big"), "rgb": rgb}


def _origin(server):
    return {"Origin": server.url.split("/view/")[0]}


@pytest.fixture
async def http():
    async with aiohttp.ClientSession() as session:
        yield session


async def _serve(inst, **kw):
    return await inst.serve_view(open_browser=False, **kw)


# --- the view message -------------------------------------------------------------


async def test_a_tab_gets_the_view_on_connect_and_after_a_state_push(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    assert server.url.startswith("http://127.0.0.1:") and server.url.endswith("/view/tree")
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    view = await _next(ws)

    assert (view["installation"], view["view"]) == ("tree", "columns")
    ctrls = view["controllers"]
    assert [c["name"] for c in ctrls] == ["t0", "t1"]
    assert all(c["frame"] and c["state"] for c in ctrls)
    assert [(c["led_count"], c["stride"], c["layout"], c["applied"]) for c in ctrls] == [
        (260, 1, "string", "string")
    ] * 2
    # The geometry is the notebook's: same strokes and runs, same bounds.
    cfg_view, runs = inst.cfg.views["columns"], {r.id: r for r in await inst.runs()}
    assert [s["run"] for s in view["strokes"]] == [s.run for s in cfg_view.strokes]
    for s, stroke in zip(view["strokes"], cfg_view.strokes):
        assert (s["start"], s["end"]) == (list(stroke.start), list(stroke.end))
    r0 = view["runs"]["t0.pin0.trunk"]
    assert (ctrls[r0["ctrl"]]["name"], r0["start"], r0["stop"]) == ("t0", 0, 40)
    lo, hi = _plot_bounds(_view_positions(cfg_view, runs))
    assert np.allclose(view["bounds"], [lo, hi], atol=1e-3)
    segs = [s for s in view["segments"] if s["ctrl"] == 0]
    assert [(s["id"], s["name"], s["start"], s["stop"]) for s in segs] == [
        (0, "t0_s0", 0, 130), (1, "t0_s1", 130, 260)
    ]
    assert {lab["name"] for lab in view["labels"]} == {"t0_s0", "t0_s1", "t1_s0", "t1_s1"}
    assert view["edges"]

    # Someone resizes a segment in the WLED app: a new view, names gone.
    fake_wled._blobs[IPS["t0"]]["state"]["seg"][0]["stop"] = 100
    view = await _next(ws, where=lambda v: v["controllers"][0]["layout"] is None)
    t0 = view["controllers"][0]
    assert t0["applied"] == "string"  # what was last applied, no longer live
    assert [s["stop"] for s in view["segments"] if s["ctrl"] == 0][0] == 100
    await server.stop()


async def test_frames_decode_to_controller_stride_and_rgb(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path, _live_max=130)
    fake_wled._blobs[IPS["t1"]]["state"]["seg"][1]["col"] = [[0, 0, 255]]
    fake_wled._blobs[IPS["t0"]]["state"]["seg"][0]["col"] = [[255, 0, 0]]
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    view = await _next(ws)
    assert [c["stride"] for c in view["controllers"]] == [2, 2]
    t0 = await _next(ws, "frame", where=lambda f: f["ctrl"] == 0)
    t1 = await _next(ws, "frame", where=lambda f: f["ctrl"] == 1)
    assert t0["stride"] == t1["stride"] == 2 and t0["rgb"].shape == (130, 3)
    assert (t0["rgb"][:65] == [255, 0, 0]).all()  # LEDs 0, 2, ... 128: segment 0
    assert (t1["rgb"][65:] == [0, 0, 255]).all()  # LEDs 130 ...: segment 1
    assert not (t1["rgb"][:65] == [0, 0, 255]).all(axis=1).any()  # segment 0 isn't blue
    await server.stop()


async def test_tabs_share_one_feed_per_controller(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    tabs = [await http.ws_connect(server.url + "/ws", headers=_origin(server)) for _ in range(3)]
    for ws in tabs:
        await _next(ws)
        await _next(ws, "frame")
    assert len(_sockets(fake_wled, "t0")) == len(_sockets(fake_wled, "t1")) == 1
    await _until(lambda: server.tabs == 3)
    await tabs[0].close()
    await _until(lambda: server.tabs == 2)
    await _next(tabs[1], "frame")
    await server.stop()


async def test_stream_view_shares_the_servers_feeds(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    stream = await inst.stream_view("columns")
    assert stream.feeds["t0"] is inst._feeds["t0"]
    assert len(_sockets(fake_wled, "t0")) == 1
    await stream.stop()
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _next(ws, "frame")  # the server's feed is still open
    assert inst._feeds["t0"].running
    await server.stop()
    assert inst._feeds == {}


# --- refusals ---------------------------------------------------------------------


async def test_a_bad_origin_or_host_is_refused(fake_wled, tmp_path, http, caplog):
    caplog.set_level(logging.WARNING, logger="wled_conductor")
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await http.ws_connect(server.url + "/ws", headers={"Origin": "http://evil.example"})
    assert e.value.status == 403
    resp = await http.post(server.url + "/reclaim", headers={"Origin": "http://evil.example"})
    assert resp.status == 403
    # DNS rebinding: a page on a name that resolves here; its Origin matches its Host.
    port = server.url.split(":")[2].split("/")[0]
    rebound = {"Host": f"evil.example:{port}", "Origin": f"http://evil.example:{port}"}
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await http.ws_connect(server.url + "/ws", headers=rebound)
    assert e.value.status == 403
    refused = [r for r in caplog.records if r.levelno == logging.WARNING and "refused" in r.getMessage()]
    assert len(refused) == 3 and "evil.example" in refused[0].getMessage()
    # Same origin, or no Origin at all (not a browser), is fine.
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _next(ws)
    ws2 = await http.ws_connect(server.url + "/ws")
    await _next(ws2)
    resp = await http.post(server.url + "/reclaim", headers={"Origin": "http://localhost:" + port, "Host": "localhost:" + port})
    assert resp.status == 200
    await server.stop()


# --- lifecycle --------------------------------------------------------------------


async def test_stop_closes_tabs_and_releases_feeds(fake_wled, tmp_path, http, caplog):
    caplog.set_level(logging.DEBUG, logger="wled_conductor")
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    assert f"serving tree at {server.url}" in caplog.text
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _next(ws)
    await _until(lambda: "tab connected" in caplog.text)
    await server.stop()
    closed = await _next(ws, "closed")
    assert closed["reason"] == "the server stopped"
    assert (await _next(ws, "close")).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
    assert not server.running and inst._feeds == {}
    assert not any(f.running for f in server.stream.feeds.values())
    with pytest.raises(aiohttp.ClientConnectionError):
        await http.get(server.url)
    await server.stop()  # again: nothing to do


async def test_a_second_serve_view_replaces_the_first(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    first = await _serve(inst)
    ws = await http.ws_connect(first.url + "/ws", headers=_origin(first))
    await _next(ws)
    second = await _serve(inst)
    closed = await _next(ws, "closed")
    assert closed["moved_to"] == second.url and "newer serve_view()" in closed["reason"]
    assert not first.running and second.running
    # The feeds carried over: never closed in between.
    assert len(_sockets(fake_wled, "t0")) == 1 and inst._feeds["t0"].running

    # Even a call that fails stops the server before it.
    with pytest.raises(KeyError):
        await _serve(inst, name="nope")
    assert not second.running and inst._feeds == {}


async def test_a_controller_without_a_frame_is_named(fake_wled, tmp_path, http, caplog, monkeypatch):
    monkeypatch.setattr("wled_conductor.view_server.FIRST_FRAME_TIMEOUT", 0.1)
    caplog.set_level(logging.WARNING, logger="wled_conductor")
    inst = await _tree(fake_wled, tmp_path)
    fake_wled._blobs[IPS["t1"]]["_live_held"] = True
    server = await _serve(inst)
    assert "no live frame yet from ['t1']" in caplog.text
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    view = await _next(ws)
    assert [(c["name"], c["frame"]) for c in view["controllers"]] == [("t0", True), ("t1", False)]
    server.stream.stall_after = 0.05
    status = await _next(ws, "status", where=lambda s: s["feeds"]["t1"]["status"] == "stalled")
    assert status["feeds"]["t0"]["status"] == "ok"
    # Its first frame brings a new view, with its stride.
    del fake_wled._blobs[IPS["t1"]]["_live_held"]
    view = await _next(ws, where=lambda v: v["controllers"][1]["frame"])
    assert view["controllers"][1]["stride"] == 1
    await server.stop()


async def test_reclaim_asks_for_the_feed_again(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    server.stream.stall_after = 0.05
    fake_wled._blobs[IPS["t0"]]["_live_taken"] = True
    await _until(lambda: server.stream.stalled("t0"))
    resp = await http.post(server.url + "/reclaim", headers=_origin(server))
    assert resp.status == 200
    assert _sockets(fake_wled, "t0")[-1].sent == [{"lv": True}, {"lv": True}]
    await _until(lambda: not server.stream.stalled("t0"))
    await server.stop()


# --- the page ---------------------------------------------------------------------


async def test_the_page_is_served_and_root_redirects_to_it(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    resp = await http.get(server.url)
    assert resp.status == 200 and resp.content_type == "text/html"
    page = await resp.text()
    assert "<canvas" in page and "/ws" in page
    assert "default-src 'none'" in resp.headers["Content-Security-Policy"]
    root = server.url.split("/view/")[0] + "/"
    resp = await http.get(root, allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"] == "/view/tree"
    await server.stop()


def test_the_page_ships_as_package_data():
    import importlib.resources
    import tomllib
    from pathlib import Path

    page = importlib.resources.files("wled_conductor") / "static" / "view.html"
    assert page.is_file()
    pyproject = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    globs = pyproject["tool"]["setuptools"]["package-data"]["wled_conductor"]
    assert any(Path("static/view.html").match(g) for g in globs)


# --- recording from the page ------------------------------------------------------


async def test_recording_from_the_page_start_progress_stop(fake_wled, tmp_path, http, caplog):
    from wled_conductor.recording import Recording

    caplog.set_level(logging.INFO, logger="wled_conductor")
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    root = tmp_path / ".wled_conductor" / "recordings" / "tree"
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    info = await (await http.get(server.url + "/recording")).json()
    assert info["root"] == str(root) and info["recording"] is None

    resp = await http.post(server.url + "/recording", json={"label": "page", "folder": "from-page"}, headers=_origin(server))
    assert resp.status == 200
    started = await resp.json()
    assert started["path"].startswith(str(root / "from-page") + "/")
    resp = await http.post(server.url + "/recording", json={}, headers=_origin(server))
    assert resp.status == 409  # one at a time

    status = await _next(ws, "status", where=lambda s: (s["recording"] or {}).get("size", 0) > 0)
    progress = status["recording"]
    assert progress["label"] == "page" and progress["folder"] == "from-page"
    assert progress["elapsed"] > 0 and progress["frames"]["t0"] > 0 and progress["frames"]["t1"] > 0

    resp = await http.post(server.url + "/recording/stop", headers=_origin(server))
    assert resp.status == 200
    written = await resp.json()
    assert written["path"] == started["path"] and written["size"] > 0
    rec = Recording.load(written["path"])
    assert rec.label == "page" and written["frames"] == {c: len(rec.frames(c)) for c in ("t0", "t1")}
    assert [r.id for r in inst.recordings(folder="from-page")] == [rec.id]
    status = await _next(ws, "status", where=lambda s: s["recording"] is None and s["last"])
    assert status["last"]["path"] == written["path"]
    assert "recording started" in caplog.text and "recording written" in caplog.text
    resp = await http.post(server.url + "/recording/stop", headers=_origin(server))
    assert resp.status == 409  # nothing to stop
    info = await (await http.get(server.url + "/recording")).json()
    assert info["folders"] == ["from-page"]
    await server.stop()


async def test_a_destination_outside_the_root_is_refused(fake_wled, tmp_path, http, caplog):
    caplog.set_level(logging.WARNING, logger="wled_conductor")
    inst = await _tree(fake_wled, tmp_path)
    root = tmp_path / "recs"
    server = await _serve(inst, recordings_root=root)
    outside = tmp_path / "outside"
    outside.mkdir()
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    for folder in ("/etc", str(outside), "../outside", "a/../../outside", "link", "link/deeper", "~/x", "a\x00b"):
        resp = await http.post(server.url + "/recording", json={"folder": folder}, headers=_origin(server))
        assert resp.status == 403, folder
        assert "recordings root" in (await resp.json())["error"]
    assert list(outside.iterdir()) == [] and not (tmp_path / "x").exists()
    assert sum("refused recording folder" in r.getMessage() for r in caplog.records) == 8
    # From another site, even a good folder is refused.
    resp = await http.post(server.url + "/recording", json={"folder": "ok"}, headers={"Origin": "http://evil.example"})
    assert resp.status == 403 and not (root / "ok").exists()
    # Inside the root is fine, and an empty folder is the root itself.
    resp = await http.post(server.url + "/recording", json={"folder": ""}, headers=_origin(server))
    assert resp.status == 200 and (await resp.json())["path"].startswith(str(root) + "/")
    await http.post(server.url + "/recording/stop", headers=_origin(server))
    await server.stop()


async def test_stopping_the_server_writes_an_open_recording(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    resp = await http.post(server.url + "/recording", json={"label": "cut"}, headers=_origin(server))
    path = (await resp.json())["path"]
    await asyncio.sleep(0.05)
    await server.stop()
    assert [r.label for r in inst.recordings()] == ["cut"] and str(inst.recordings()[0].path) == path


async def test_a_page_recordings_problems_are_logged_and_shown_not_warned(fake_wled, tmp_path, http, caplog):
    import warnings

    caplog.set_level(logging.WARNING, logger="wled_conductor")
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    fake_wled._blobs[IPS["t1"]]["_live_taken"] = True  # t1 sends nothing from now on
    await asyncio.sleep(0.02)
    await http.post(server.url + "/recording", json={}, headers=_origin(server))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await asyncio.sleep(0.05)
        resp = await http.post(server.url + "/recording/stop", headers=_origin(server))
    written = await resp.json()
    assert resp.status == 200 and written["frames"]["t1"] == 0
    assert any("no frames from ['t1']" in w for w in written["warnings"])
    assert "no frames from ['t1']" in caplog.text
    await server.stop()
