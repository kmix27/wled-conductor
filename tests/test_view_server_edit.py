"""Editing a view's strokes from the browser page: the server's endpoints and messages.

As in test_view_server.py, a fake two-controller tree is served on
127.0.0.1 and aiohttp clients stand in for tabs. Its "columns" view
has eight strokes, one per run (each string a trunk, 40 LEDs, then a
branch, 90): t0's strings at x = 0 and 8, t1's at 24 and 32.
"""

import json

import pytest

from test_view_server import _next, _origin, _serve, _tree, _until, http  # noqa: F401
from test_view_server_binding import RUNS, _both, _post, _realtime
from wled_conductor.live_view import Stroke, View


async def _edit(http, server, name="columns", **body):
    return await _post(http, server, "/edit", {"name": name, **body})


async def _act(http, server, path, step, **body):
    return await _post(http, server, "/edit/" + path, {"step": step, **body})


# --- starting and the message -------------------------------------------------------


async def test_editing_starts_in_every_tab_with_the_view_as_its_draft(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    tabs = [await http.ws_connect(server.url + "/ws", headers=_origin(server)) for _ in range(2)]
    for ws in tabs:
        assert await _next(ws, "edit") == {"type": "edit", "active": False}
    status, data = await _edit(http, server)
    assert status == 200, data
    e = data["edit"]
    assert (e["name"], e["step"], e["saved"], e["undo"], e["redo"]) == ("columns", 0, True, False, False)
    assert [line["run"] for line in e["lines"]] == RUNS and e["free"] == [] and e["problems"] == []
    assert e["lines"][0] == {"run": "t0.pin0.trunk", "start": [0.0, 0.0], "end": [0.0, 40.0]}
    for ws in tabs:
        await _next(ws, "edit", where=lambda m: m["active"])
        v = await _next(ws, "view", where=lambda m: m["view"] == "columns")
        assert len(v["strokes"]) == 8 and len(v["runs"]) == 8
    assert server.editor is not None and server.binder is None
    # Editing it again is a no-op; another view, or a new one over it, is refused.
    assert (await _edit(http, server))[0] == 200
    status, data = await _edit(http, server, "other", new=True)
    assert status == 409 and "already editing" in data["error"]
    await server.stop()
    assert server.editor is None


async def test_bad_starts_are_refused(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    for body, code, words in [
        ({"name": "nope"}, 404, "no view 'nope'"),
        ({"name": "columns", "new": True}, 409, "overwrite"),
        ({"name": " "}, 400, "name"),
    ]:
        status, data = await _post(http, server, "/edit", body)
        assert status == code and words in data["error"], (body, status, data)
    status, data = await _act(http, server, "add", 0, start=[0, 0], end=[1, 1])
    assert status == 409 and "not editing" in data["error"]
    status, _ = await _post(http, server, "/edit", {"name": "columns"}, headers={"Origin": "http://evil.example"})
    assert status == 403
    assert server.editor is None
    await server.stop()


# --- edits ------------------------------------------------------------------------


async def test_edits_reach_every_tab_and_a_stale_one_is_refused(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _edit(http, server)

    status, data = await _act(http, server, "move", 0, index=1, end=[10, 120])
    assert status == 200, data
    assert data["edit"]["lines"][1]["end"] == [10.0, 120.0] and data["edit"]["step"] == 1
    assert not data["edit"]["saved"] and data["edit"]["undo"]
    e, v = await _both_edit(ws, lambda m: m.get("step") == 1, lambda m: m["strokes"][1]["end"] == [10, 120])
    assert v["strokes"][1] == {"run": "t0.pin0.branch", "start": [0, 40], "end": [10, 120]}
    # Another tab moved first: this edit was made on step 0.
    status, data = await _act(http, server, "remove", 0, index=1)
    assert status == 409 and data["stale"] and data["edit"]["step"] == 1
    assert len(server.editor.lines) == 8
    status, data = await _act(http, server, "move", 1, index=1, end=[0, 40])
    assert status == 422 and "different points" in data["error"]
    status, data = await _act(http, server, "move", 1, index=1)
    assert status == 400 and "start, end" in data["error"]
    status, data = await _act(http, server, "move", 1, index=1, end=[1, "x"])
    assert status == 400 and "[x, y]" in data["error"]
    await server.stop()


async def test_add_assign_reverse_remove_undo_redo(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    await _edit(http, server)
    status, data = await _act(http, server, "remove", 0, index=7)
    assert status == 200 and data["edit"]["free"] == ["t1.pin1.branch"]
    assert data["edit"]["problems"] == ["runs not in the view: t1.pin1.branch"]
    status, data = await _act(http, server, "add", 1, start=[40, 0], end=[40, 90])
    assert status == 200 and data["index"] == 7 and data["edit"]["lines"][7]["run"] is None
    status, data = await _act(http, server, "run", 2, index=7, run="t1.pin1.branch")
    assert status == 200 and data["edit"]["free"] == [] and data["edit"]["problems"] == []
    status, data = await _act(http, server, "run", 3, index=7, run="t0.pin0.trunk")
    assert status == 422 and "already line 0's" in data["error"]
    status, data = await _act(http, server, "reverse", 3, index=7)
    assert data["edit"]["lines"][7] == {"run": "t1.pin1.branch", "start": [40.0, 90.0], "end": [40.0, 0.0]}
    status, data = await _act(http, server, "add", 4, start=[50, 0], end=[60, 0], run="t0.pin0.trunk")
    assert status == 422
    status, data = await _act(http, server, "undo", 4)
    assert status == 200 and data["undone"] and data["edit"]["lines"][7]["start"] == [40.0, 0.0]
    status, data = await _act(http, server, "redo", 5)
    assert status == 200 and data["redone"] and not data["edit"]["redo"]
    # The page shows the draft: the moved stroke and its LEDs.
    assert server.stream.view.strokes[7] == Stroke("t1.pin1.branch", (40.0, 90.0), (40.0, 0.0))
    await server.stop()


async def _both_edit(ws, edit=lambda m: True, view=lambda m: True):
    """Return the next edit and view messages matching each test."""
    import asyncio
    import json

    import aiohttp

    found = {}
    deadline = asyncio.get_running_loop().time() + 2.0
    while len(found) < 2:
        left = deadline - asyncio.get_running_loop().time()
        assert left > 0, f"never got both; have {sorted(found)}"
        msg = await ws.receive(timeout=left)
        if msg.type != aiohttp.WSMsgType.TEXT:
            continue
        data = json.loads(msg.data)
        test = {"edit": edit, "view": view}.get(data["type"])
        if test is not None and data["type"] not in found and test(data):
            found[data["type"]] = data
    return found["edit"], found["view"]


# --- saving and closing -------------------------------------------------------------


async def test_save_writes_the_file_and_close_watches_the_saved_view(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    inst.save_cfg("tree", directory=tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _edit(http, server)
    await _act(http, server, "move", 0, index=0, start=[-5, 0])
    await _act(http, server, "add", 1, start=[50, 0], end=[60, 0])
    status, data = await _post(http, server, "/edit/save")
    assert status == 200, data
    assert str(inst.cfg.path) in data["message"] and "1 line(s) with no run" in data["message"]
    assert data["edit"]["saved"] and data["edit"]["message"] == data["message"]
    assert inst.cfg.views["columns"].strokes[0].start == (-5.0, 0.0)
    assert '-5.0' in inst.cfg.path.read_text()
    status, data = await _post(http, server, "/edit/end")
    assert status == 200 and data["view"] == "columns" and server.editor is None
    e, v = await _both_edit(ws, lambda m: not m["active"], lambda m: m["strokes"][0]["start"] == [-5, 0])
    assert len(v["strokes"]) == 8
    await server.stop()


async def test_closing_without_saving_drops_the_draft(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _edit(http, server)
    await _act(http, server, "remove", 0, index=0)
    await _post(http, server, "/edit/end")
    await _both_edit(ws, lambda m: not m["active"], lambda m: len(m["strokes"]) == 8)
    assert len(inst.cfg.views["columns"].strokes) == 8
    await server.stop()


async def test_a_failed_save_leaves_the_config_as_it_was(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    inst.save_cfg("tree", directory=tmp_path)
    server = await _serve(inst)
    await _edit(http, server, "drawn", new=True)
    await _act(http, server, "add", 0, start=[0, 0], end=[0, 40], run="t0.pin0.trunk")
    inst.cfg.path.write_text(inst.cfg.path.read_text() + " ")  # a hand edit since loading
    status, data = await _post(http, server, "/edit/save")
    assert status == 500 and "saving failed" in data["error"] and not data["edit"]["saved"]
    assert "drawn" not in inst.cfg.views
    await server.stop()


# --- a new view, drawn in the page --------------------------------------------------


async def test_a_new_view_is_drawn_from_nothing(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    status, data = await _edit(http, server, "drawn", new=True)
    assert status == 200 and data["edit"]["lines"] == [] and data["edit"]["free"] == RUNS
    assert not data["edit"]["saved"]
    v = await _next(ws, "view", where=lambda m: m["view"] == "drawn")
    (lx, ly), (hx, hy) = v["bounds"]
    assert lx < 0 and ly < 0 and hx > 100 and hy > 60  # room to draw
    await _act(http, server, "add", 0, start=[0, 0], end=[0, 40], run="t0.pin0.trunk")
    await _post(http, server, "/edit/save")
    assert inst.cfg.views["drawn"].to_json() == View([Stroke("t0.pin0.trunk", (0, 0), (0, 40))]).to_json()
    await server.stop()


async def test_overwrite_starts_a_new_view_over_an_old_one(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    status, data = await _edit(http, server, new=True, overwrite=True)
    assert status == 200 and data["edit"]["lines"] == [] and not data["edit"]["saved"]
    await server.stop()


# --- binding the lines with no run --------------------------------------------------


async def test_unbound_lines_are_bound_with_the_lights_on_then_editing_resumes(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    ws = await http.ws_connect(server.url + "/ws", headers=_origin(server))
    await _edit(http, server)
    for step in range(2):  # t1's second string leaves the view
        await _act(http, server, "remove", step, index=6)
    await _act(http, server, "add", 2, start=[40, 0], end=[40, 40])
    await _act(http, server, "add", 3, start=[40, 40], end=[40, 130])
    await _act(http, server, "add", 4, start=[90, 0], end=[90, 9])  # a line no run lights

    status, data = await _post(http, server, "/edit/bind")
    assert status == 200, data
    b = data["binding"]
    assert b["runs"] == 2 and b["current"]["run"] == "t1.pin1.trunk" and len(b["lines"]) == 3
    assert server.editor is None and server.binder is not None
    v = json.loads(server._view_text)
    assert len(v["strokes"]) == 6 and len(v["runs"]) == 8  # the kept strokes, lit
    assert v["bounds"][1][0] > 90  # fitted to them and every line to bind
    await _until(lambda: _realtime(fake_wled, "t1"))
    assert set(_realtime(fake_wled, "t1")[-1][1]) <= set(range(130, 170))  # t1's second trunk chases

    await _post(http, server, "/bind/click", {"x": 40, "y": 1, "step": 0})
    await _post(http, server, "/bind/click", {"x": 40, "y": 129, "step": 1})  # from its far end
    status, data = await _post(http, server, "/bind/end")
    assert status == 200
    e = await _next(ws, "edit", where=lambda m: m["active"] and "bound" in m["message"])
    assert [line["run"] for line in e["lines"]] == [*RUNS, None]
    assert e["lines"][7] == {"run": "t1.pin1.branch", "start": [40.0, 130.0], "end": [40.0, 40.0]}
    assert e["lines"][8]["start"] == [90.0, 0.0] and not e["saved"] and "not saved yet" in e["message"]
    assert server.binder is None and inst._binder is None and server.editor is not None
    await _until(lambda: _realtime(fake_wled, "t1")[-1][0] == 0)  # the lights are handed back
    await server.stop()


async def test_a_saved_binding_of_new_lines_saves_the_whole_view(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    await _edit(http, server)
    await _act(http, server, "remove", 0, index=7)
    await _act(http, server, "add", 1, start=[40, 40], end=[40, 130])
    await _post(http, server, "/edit/bind")
    await _post(http, server, "/bind/click", {"x": 40, "y": 41, "step": 0})
    status, data = await _post(http, server, "/bind/save")
    assert status == 200 and data["binding"]["saved"]
    assert [s.run for s in inst.cfg.views["columns"].strokes] == RUNS
    await _post(http, server, "/bind/end")
    await _until(lambda: server.editor is not None)
    e = server._edit_message_json()
    assert e["saved"] and "and saved the view" in e["message"] and e["free"] == []
    await server.stop()


async def test_binding_needs_lines_with_no_run_and_runs_to_bind(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    await _edit(http, server)
    status, data = await _post(http, server, "/edit/bind")
    assert status == 422 and "no lines without a run" in data["error"]
    await _act(http, server, "add", 0, start=[90, 0], end=[90, 9])
    status, data = await _post(http, server, "/edit/bind")
    assert status == 422 and "every run is in the view" in data["error"]
    await server.stop()


# --- what editing excludes --------------------------------------------------------


async def test_editing_excludes_recording_and_binding_a_drawing(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    status, _ = await _post(http, server, "/recording", {"label": "x"})
    assert status == 200
    status, data = await _edit(http, server)
    assert status == 409 and "recording" in data["error"]
    await _post(http, server, "/recording/stop")
    assert (await _edit(http, server))[0] == 200
    status, data = await _post(http, server, "/recording", {"label": "y"})
    assert status == 409 and "editing" in data["error"]
    status, data = await _post(http, server, "/bind", {"name": "x", "lines": [[[0, 0], [0, 1]]]})
    assert status == 409 and "editing" in data["error"]
    await server.stop()


async def test_bind_view_from_the_notebook_drops_a_draft(fake_wled, tmp_path, http, caplog):
    from test_view_server_binding import SVG
    from wled_conductor.live_view import Drawing

    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    await _edit(http, server)
    await _act(http, server, "remove", 0, index=0)
    binder = await inst.bind_view("trial", Drawing.from_svg(SVG), open_browser=False)
    assert server.binder is binder and server.editor is None
    assert "draft of view 'columns' was dropped" in caplog.text
    await _post(http, server, "/bind/end")
    await _until(lambda: server.binder is None)
    assert server.name == "columns" and len(server.stream.view.strokes) == 8  # what was watched before
    await server.stop()


# --- from Python ----------------------------------------------------------------------


async def test_edit_view_edits_in_the_running_page(fake_wled, tmp_path, http):
    inst = await _tree(fake_wled, tmp_path)
    server = await _serve(inst)
    assert await inst.edit_view(open_browser=False) is server
    assert server.editor is not None and server._edit_name == "columns"
    assert await inst.edit_view(open_browser=False) is server  # re-running the cell
    with pytest.raises(RuntimeError, match="already editing"):
        await inst.edit_view("other", new=True, open_browser=False)
    await server.stop()


async def test_edit_view_starts_a_page_and_refuses_what_it_cant_edit(fake_wled, tmp_path):
    inst = await _tree(fake_wled, tmp_path)
    with pytest.raises(KeyError, match="no view 'nope'"):
        await inst.edit_view("nope", open_browser=False)
    with pytest.raises(ValueError, match="already exists"):
        await inst.edit_view("columns", new=True, open_browser=False)
    server = await inst.edit_view("drawn", new=True, open_browser=False)
    assert server.running and server.editor.lines == [] and server._edit_name == "drawn"
    await server.stop()
