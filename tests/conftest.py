"""Shared test fixtures: a fake WLED HTTP client so tests never touch the
network or a real controller.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os

# Render plots headlessly. A GUI backend (macOS's default) opens a real
# window, and plt.show() blocks the run until someone closes it.
os.environ["MPLBACKEND"] = "Agg"

import pytest


def _fake_mac(ip: str) -> str:
    """Deterministic 12-hex-char fake MAC derived from an IP -- test
    fixtures only, mirrors WLED's real info.mac format (lowercase hex, no
    colons)."""
    return hashlib.md5(ip.encode()).hexdigest()[:12]


def make_json_blob(
    ip: str,
    n_seg: int = 2,
    seg_len: int = 130,
    state_extra: dict | None = None,
    seg_extra: dict | None = None,
    buses: list[dict] | None = None,
    maxseg: int | None = 32,
) -> dict:
    """Build a minimal but realistic /json response shape for a fake device.

    ``state_extra``/``seg_extra`` let a test simulate a firmware version that
    sends fields this package doesn't (yet) model -- e.g. WLED 0.16's new
    top-level ``bs`` (blending style) field -- without hand-rolling a whole
    blob each time.

    ``buses`` seeds ``/json/cfg``'s ``hw.led.ins[]`` (physical bus/output
    config -- see ``Bus`` in models.py and ``Device.fetch_buses()``).
    Defaults to a single bus spanning the whole device on pin 2 -- matches
    the common single-physical-string-per-device test fixture shape. Pass
    a list of raw ``ins[]``-shaped dicts (e.g.
    ``[{"pin": [2], "start": 0, "len": 130}, {"pin": [3], "start": 130,
    "len": 130}]``) to simulate a controller driving multiple physical
    strings.
    """
    seg = []
    for i in range(n_seg):
        s = {
            "id": i,
            "start": i * seg_len,
            "stop": (i + 1) * seg_len,
            "len": seg_len,
            "grp": 1,
            "spc": 0,
            "of": 0,
            "on": True,
            "frz": False,
            "bri": 255,
            "cct": 127,
            "col": [[255, 255, 255], [0, 0, 0], [0, 0, 0]],
            "fx": 0,
            "sx": 128,
            "ix": 128,
            "pal": 0,
            "sel": i == 0,
            "rev": False,
            "mi": False,
        }
        if seg_extra:
            s.update(seg_extra)
        seg.append(s)
    state = {
        "on": True,
        "bri": 128,
        "transition": 7,
        "ps": -1,
        "pl": -1,
        "nl": {"on": False, "dur": 60, "mode": 0, "tbri": 0, "rem": -1},
        "udpn": {"send": False, "recv": True},
        "lor": 0,
        "mainseg": 0,
        "seg": seg,
    }
    if state_extra:
        state.update(state_extra)
    if buses is None:
        buses = [
            {
                "pin": [2],
                "start": 0,
                "len": n_seg * seg_len,
                "order": 0,
                "type": 22,
                "rev": False,
                "skip": 0,
            }
        ]
    leds = {"count": n_seg * seg_len}
    if maxseg is not None:
        # info.leds.maxseg -- real but not reliably present on every
        # firmware version (see Device.maxseg's docstring); pass
        # maxseg=None to simulate a controller whose firmware doesn't
        # populate it, exercising Installation._maxseg_for()'s override/
        # raise fallback tiers.
        leds["maxseg"] = maxseg
    return {
        "state": state,
        "info": {
            "ip": ip,
            "name": f"wled-{ip}",
            "mac": _fake_mac(ip),
            "leds": leds,
        },
        "effects": ["Solid", "Blink", "Breathe"],
        "palettes": ["Default", "Random Cycle", "Primary"],
        # /json/fxdata -- one metadata string per entry in "effects", same
        # order/length (parse_effects() requires this). See
        # parse_effect_metadata.py for the "<params>;<colors>;<palette>;
        # <flags>;<defaults>" format.
        "fxdata": ["", "!,!;;;1", "!,!;!;!;1"],
        # /presets.json -- WLED serves this with string-typed numeric keys
        # even though ids are ints everywhere else in the API.
        "presets": {
            "1": {"n": "Warm White", "on": True, "bri": 200},
            "2": {"n": "Party", "on": True, "bri": 255},
        },
        # /json/cfg serves the same serializeConfig() output WLED writes
        # to cfg.json on disk; hw.led.ins[] is the per-bus/output
        # config Device.fetch_buses() parses. See make_json_blob's
        # docstring for how to seed multiple physical buses.
        "cfg": {"hw": {"led": {"ins": buses, "total": n_seg * seg_len}}},
    }


def _build_palx_page(blob: dict, page: int) -> dict:
    """Simulated /json/palx?page=N response for one page: {"m": max_page,
    "p": {"<id>": <raw gradient stop data>, ...}}. Shared by
    FakeWLEDClient._palx_page (parses `page` from a request uri, for
    anything still going through FakeWLEDClient.request()) and
    _fake_fetch_palx_page (Device._fetch_palx_page's test stand-in, which
    gets `page` directly -- see the fake_wled fixture below for why
    fetch_custom_palette_data() needs its own separate patch point).
    Seed a blob's custom/usermod palette data for a test via
    blob["_palx_entries"] = {200: [...], 199: [...], ...} and, optionally,
    blob["_palx_per_page"] to force multiple pages.
    """
    entries: dict[int, list] = blob.get("_palx_entries", {})
    per_page = blob.get("_palx_per_page", 8)
    # Ascending id order, as a real device pages them: state_defined ids
    # 0-5 first, then built-in ids ascending, then whatever custom/usermod
    # ids are occupied. setup_palette_index()/index_mutable_palettes()'s
    # first_mutable_page detection depends on walking pages in that
    # order.
    ids = sorted(entries.keys())
    max_page = max(0, (len(ids) - 1) // per_page) if ids else 0
    page = min(page, max_page)
    start = page * per_page
    page_ids = ids[start : start + per_page]
    return {"m": max_page, "p": {str(i): entries[i] for i in page_ids}}


async def _fake_fetch_palx_page(self, page: int) -> dict:
    """Monkeypatched over Device._fetch_palx_page by the fake_wled fixture.

    fetch_custom_palette_data() talks to /json/palx via raw aiohttp
    instead of the wled client, to work around an upstream pagination bug
    (see that method's docstring) -- which means it doesn't go through the
    `WLED` name FakeWLEDClient normally substitutes for, and needs its own
    patch point instead. Device._fetch_palx_page(page) is that point: it's
    the one place fetch_custom_palette_data() actually touches the
    network, split out for exactly this reason.
    """
    return _build_palx_page(FakeWLEDClient._blobs[self.ip], page)


async def _fake_post_upload(self, filename: str, body: bytes) -> None:
    """Monkeypatched over Device._post_upload by the fake_wled fixture.

    write_custom_palette()/push_palette() talk to /upload via raw aiohttp
    instead of the wled client (same reason as _fetch_palx_page: there's
    no file-upload support in python-wled), so it needs its own patch
    point too. Mimics just enough of firmware's handleUpload() +
    loadCustomPalettes() round trip for tests: parses the palette id back
    out of the uploaded filename, unflattens the {"palette": [...]} body
    into /json/palx's [[pos,r,g,b],...] shape, and seeds it into the
    blob's _palx_entries so a follow-up update_palettes() sees it -- plus
    bumping info.cpalcount, mirroring the real device's rescan on upload.
    Every call is also recorded verbatim in blob["_uploaded_palettes"] for
    tests that want to assert on the exact wire body.
    """
    blob = FakeWLEDClient._blobs[self.ip]
    blob.setdefault("_uploaded_palettes", []).append({"filename": filename, "body": body})
    n = int(filename.removeprefix("palette").removesuffix(".json"))
    palette_id = self.custom_palette_base - n
    flat = json.loads(body)["palette"]
    raw = [list(flat[i : i + 4]) for i in range(0, len(flat), 4)]
    blob.setdefault("_palx_entries", {})[palette_id] = raw
    blob["info"]["cpalcount"] = max(blob["info"].get("cpalcount") or 0, n + 1)


def build_live_frame(blob: dict) -> bytes:
    """Simulated WebSocket live frame for a fake device's current state.

    Each LED shows its segment's first color when the segment and the
    light are on (an approximation of Solid), else black. Like the
    firmware, only every n-th LED is sent once the count passes a cap:
    blob["_live_max"] (default 1024). blob["_live_frame"] overrides the
    whole message (e.g. a 2D frame, or garbage).
    """
    if "_live_frame" in blob:
        return blob["_live_frame"]
    state = blob["state"]
    count = blob["info"]["leds"]["count"]
    rgb = [(0, 0, 0)] * count
    if state.get("on", True):
        for seg in state.get("seg", []):
            if seg.get("on", True):
                col = tuple((seg.get("col") or [[0, 0, 0]])[0][:3])
                for i in range(seg.get("start", 0), min(seg.get("stop", 0), count)):
                    rgb[i] = col
    n = (count - 1) // blob.get("_live_max", 1024) + 1
    return b"L\x01" + bytes(v for i in range(0, count, n) for v in rgb[i])


async def _fake_fetch_live_frame_bytes(self, timeout: float) -> bytes:
    """Monkeypatched over Device._fetch_live_frame_bytes by the fake_wled
    fixture: the live feed is a raw aiohttp WebSocket, its own seam like
    _fetch_palx_page. blob["_live_timeout"] = True simulates a feed held
    by another client."""
    from wled_conductor.live_view import LiveFeedTimeout

    blob = FakeWLEDClient._blobs[self.ip]
    if blob.get("_live_timeout"):
        raise LiveFeedTimeout(f"{self.ip}: no live frame within {timeout:g}s")
    return build_live_frame(blob)


async def _fake_send_udp(self, packets: list) -> None:
    """Monkeypatched over Device._send_udp by the fake_wled fixture.

    Decodes DNRGB realtime packets back into one frame per call and
    records it as blob["_realtime"]: [(timeout, {index: (r, g, b)} of
    the non-black LEDs, led_count), ...].
    """
    blob = FakeWLEDClient._blobs[self.ip]
    lit = {}
    timeout = None
    count = 0
    for p in packets:
        assert p[0] == 4, "not a DNRGB packet"
        timeout = p[1]
        start = (p[2] << 8) | p[3]
        body = p[4:]
        for k in range(len(body) // 3):
            rgb = tuple(body[3 * k : 3 * k + 3])
            if any(rgb):
                lit[start + k] = rgb
        count = max(count, start + len(body) // 3)
    blob.setdefault("_realtime", []).append((timeout, lit, count))


class FakeLiveSocket:
    """Stand-in for the WebSocket Device._live_socket() yields.

    Sends what WLED sends: the full state on connect, {"success": true}
    after {"lv": true}, then a live frame (build_live_frame) every few
    milliseconds and the full state again whenever blob["state"]
    changes. blob["_live_taken"] = True stops frames, as when another
    client takes the feed; sending {"lv": true} again takes it back.
    blob["_live_held"] = True keeps frames away regardless (a client
    that keeps re-asking). blob["_live_close"] = True closes the socket.
    """

    def __init__(self, blob: dict):
        self.blob = blob
        self.sent: list = []
        self._queue: list = []
        self._last_state = None
        self._live = False
        self._push_state()

    def _push_state(self):
        import aiohttp

        self._last_state = copy.deepcopy(self.blob["state"])
        self._queue.append((aiohttp.WSMsgType.TEXT, json.dumps({"state": self.blob["state"], "info": self.blob["info"]})))

    async def send_json(self, data):
        import aiohttp

        self.sent.append(data)
        if data.get("lv"):
            self._live = True
            self.blob.pop("_live_taken", None)
            self._queue.append((aiohttp.WSMsgType.TEXT, json.dumps({"success": True})))

    async def receive(self):
        import asyncio
        import types

        import aiohttp

        while True:
            if self.blob.get("_live_close"):
                return types.SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None)
            if self.blob["state"] != self._last_state:
                self._push_state()
            if self._queue:
                kind, data = self._queue.pop(0)
                return types.SimpleNamespace(type=kind, data=data)
            await asyncio.sleep(0.005)
            if self._live and not self.blob.get("_live_taken") and not self.blob.get("_live_held"):
                return types.SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=build_live_frame(self.blob))


def _fake_live_socket(self):
    """Monkeypatched over Device._live_socket by the fake_wled fixture."""
    import contextlib

    @contextlib.asynccontextmanager
    async def opened():
        sock = FakeLiveSocket(FakeWLEDClient._blobs[self.ip])
        FakeWLEDClient._blobs[self.ip].setdefault("_live_sockets", []).append(sock)
        yield sock

    return opened()


class FakeWLEDClient:
    """Drop-in stand-in for wled.WLED that mutates an in-memory blob instead
    of talking to a real controller over HTTP."""

    _blobs: dict[str, dict] = {}

    def __init__(self, ip):
        self.ip = ip
        if ip not in FakeWLEDClient._blobs:
            FakeWLEDClient._blobs[ip] = make_json_blob(ip)

    async def request(self, uri="", method="GET", data=None):
        blob = FakeWLEDClient._blobs[self.ip]

        # Failure injection for exercising Installation._create_one()'s
        # outer retry (see test_installation.py). blob["_fail_with"] =
        # {uri: SomeException(...)} raises that exception every time a
        # given uri is requested -- used for both "permanently
        # unreachable" (WLEDConnectionError on every attempt) and "not a
        # connection problem, don't retry" (some other exception) cases.
        fail_with = blob.get("_fail_with", {})
        if uri in fail_with:
            raise fail_with[uri]

        if uri == "/json" and method == "GET":
            # blob["_json_override"] = {...} simulates WLED's heap-pressure
            # truncation: a "successful" /json response (no exception)
            # that's missing one or more expected top-level keys -- see
            # Device.create()'s _json_response_complete() check. Returned
            # verbatim in place of the normal full blob.
            if "_json_override" in blob:
                return copy.deepcopy(blob["_json_override"])
            return copy.deepcopy(blob)
        if uri == "/json/eff" and method == "GET":
            return copy.deepcopy(blob["effects"])
        if uri == "/json/fxdata" and method == "GET":
            return copy.deepcopy(blob["fxdata"])
        if uri == "/presets.json" and method == "GET":
            # blob["_deferred_psave"] = True mimics WLED's handlePresets():
            # a JSON-API psave is written to flash by the main loop, after
            # the POST returns, so the first /presets.json read after it
            # still shows the old file; the write lands once that read is
            # served.
            out = copy.deepcopy(blob["presets"])
            for pid, entry in blob.pop("_pending_psaves", []):
                blob["presets"][pid] = entry
            return out
        if uri == "/json/state" and method == "POST":
            self._apply_state_patch(blob["state"], data or {})
            if (data or {}).get("psave") is not None:
                self._apply_psave(blob, data)
            # A preset load restores the preset's saved segments, as WLED's
            # applyPreset() does for one saved with segment bounds.
            preset = blob["presets"].get(str((data or {}).get("ps")))
            if preset is not None and "seg" in preset:
                blob["state"]["seg"] = copy.deepcopy(preset["seg"])
            return copy.deepcopy(blob["state"])
        if uri.startswith("/json/palx") and method == "GET":
            return self._palx_page(blob, uri)
        if uri == "/json/cfg" and method == "GET":
            return copy.deepcopy(blob["cfg"])
        raise ValueError(f"FakeWLEDClient doesn't know how to handle {method} {uri}")

    def _palx_page(self, blob: dict, uri: str) -> dict:
        """Mimic WLED's paginated /json/palx?page=N -- returns
        {"m": max_page, "p": {"<id>": <raw gradient stop data>, ...}}.
        Seed a blob's custom/usermod palette data for a test via
        blob["_palx_entries"] = {200: [...], 199: [...], ...} and,
        optionally, blob["_palx_per_page"] to force multiple pages.
        """
        page = 0
        if "?" in uri:
            query = uri.split("?", 1)[1]
            params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            page = int(params.get("page", 0))
        return _build_palx_page(blob, page)

    def _apply_state_patch(self, state: dict, data: dict):
        seg_patch = data.get("seg")
        for k, v in data.items():
            if k == "seg":
                continue
            state[k] = v
        if seg_patch is not None:
            by_id = {s["id"]: s for s in state["seg"]}
            for patch in seg_patch:
                if "id" not in patch:
                    continue
                sid = patch["id"]
                if sid in by_id:
                    by_id[sid].update(patch)
                else:
                    by_id[sid] = dict(patch)
            # Real WLED deletes a segment when stop <= start (0 is the
            # documented, recommended way to request a delete -- kno.wled.ge's
            # JSON API) rather than leaving a degenerate stub behind. Mirror
            # that here so tests can exercise Installation.apply_layout()'s
            # actual deletion behavior, not a fake-client-only leftover.
            def _is_deleted(seg: dict) -> bool:
                start = seg.get("start", 0) or 0
                stop = seg.get("stop")
                return stop is not None and stop <= start

            state["seg"] = [s for s in by_id.values() if not _is_deleted(s)]
            state["seg"].sort(key=lambda s: s["id"])

    def _apply_psave(self, blob: dict, data: dict) -> None:
        """Mimic WLED's savePreset() (presets.cpp) landing a "psave"
        request in presets.json -- a simplified approximation (real WLED
        also snapshots more state fields), good enough for a test to
        confirm a saved preset's "n"/"seg" round-trip through a
        subsequent /presets.json GET. Deliberately does NOT reproduce the
        firmware's 32-byte strlcpy() name truncation -- wled_conductor now
        raises before ever sending a name that long, so nothing here
        needs to exercise the truncated-on-device case."""
        pid = data["psave"]
        state = blob["state"]
        if data.get("o") and data.get("playlist") is not None:
            # WLED saves the request's playlist, not the live state.
            entry = {"playlist": copy.deepcopy(data["playlist"]), "on": True,
                     "n": data.get("n", f"Preset {pid}")}
            if blob.get("_deferred_psave"):
                blob.setdefault("_pending_psaves", []).append((str(pid), entry))
            else:
                blob["presets"][str(pid)] = entry
            return
        entry = {"n": data.get("n", f"Preset {pid}"), "on": state.get("on", True)}
        if data.get("ib"):
            entry["bri"] = state.get("bri")
        if data.get("sb", True):
            entry["seg"] = copy.deepcopy(state.get("seg", []))
        if blob.get("_deferred_psave"):
            blob.setdefault("_pending_psaves", []).append((str(pid), entry))
        else:
            blob["presets"][str(pid)] = entry

    async def close(self):
        return None

    @classmethod
    def reset(cls):
        cls._blobs = {}


def _spy_on_illuminate(device):
    """Wrap ``device.illuminate_index`` with a spy recording ``(idx,
    color_tuple)`` for every call, then delegating to the real
    implementation. Used to verify the black-out-before-light pattern
    ruler_sweep/bisect_boundary/BoundarySlider all follow."""
    calls: list[tuple[int, tuple]] = []
    original = device.illuminate_index

    def spy(idx, color, seg_id=0):
        calls.append((idx, tuple(color.list)))
        return original(idx, color, seg_id=seg_id)

    device.illuminate_index = spy
    return calls


def _seg_state_sans_i(segment) -> dict:
    """A Segment's full state dict with the transient ``i`` (individual-LED
    override) field stripped. Real WLED never echoes ``i`` back in state
    responses (see ``Segment``'s docstring in ``models.py``), but
    ``FakeWLEDClient``'s simplistic dict-merge patching persists whatever
    was last sent under ``i`` between calls -- a fake-client-only
    artifact, not real device behavior. Use this instead of raw
    ``.todict()`` when asserting a ruler_sweep/bisect_boundary/
    boundary_slider ``restore()``/``Device.restore()`` brought a segment
    back to its pre-tool state; comparing raw ``.todict()`` would
    spuriously fail on this artifact even though the restore is correct."""
    return {k: v for k, v in segment.todict().items() if k != "i"}


def _assert_black_between_each_light(calls):
    """Verifies the light/black/light/black/... pattern: the first call
    lights (not black), and every subsequent pair is (black the just-lit
    pixel, light the next one)."""
    BLACK = (0, 0, 0)
    assert calls, "expected at least one illuminate_index call"
    assert calls[0][1] != BLACK
    lit_idx = calls[0][0]
    for black_call, light_call in zip(calls[1::2], calls[2::2]):
        assert black_call == (lit_idx, BLACK)
        assert light_call[1] != BLACK
        lit_idx = light_call[0]


@pytest.fixture(autouse=True)
def _reset_show_log():
    """Undo any `show_log()` a test (or a docs example) turned on."""
    yield
    from wled_conductor import show_log

    show_log(None)


@pytest.fixture(autouse=True)
def fake_wled(monkeypatch, tmp_path):
    FakeWLEDClient.reset()
    # Device.create() routes its /json*/presets.json fetches through
    # _fetch_sequential() (in _async.py), which does its own
    # `from wled import WLED` -- a separate name binding from the one in
    # device.py. Both need patching, or _fetch_sequential silently talks
    # to the real network.
    monkeypatch.setattr("wled_conductor.device.WLED", FakeWLEDClient)
    monkeypatch.setattr("wled_conductor._async.WLED", FakeWLEDClient)
    # fetch_custom_palette_data() doesn't go through WLED/FakeWLEDClient at
    # all (see _fake_fetch_palx_page's docstring) -- patch its own seam too.
    monkeypatch.setattr("wled_conductor.device.Device._fetch_palx_page", _fake_fetch_palx_page)
    # write_custom_palette()/push_palette() upload via raw aiohttp too -- see
    # _fake_post_upload's docstring for why it needs its own patch point.
    monkeypatch.setattr("wled_conductor.device.Device._post_upload", _fake_post_upload)
    # The long-lived live feed (LiveFeed/stream_view()): its own seam.
    monkeypatch.setattr("wled_conductor.device.Device._live_socket", _fake_live_socket)
    # UDP realtime (send_realtime()/release_realtime()): its own seam.
    monkeypatch.setattr("wled_conductor.device.Device._send_udp", _fake_send_udp)
    # The live feed (fetch_live_frame()) is a raw aiohttp WebSocket: its own seam.
    monkeypatch.setattr(
        "wled_conductor.device.Device._fetch_live_frame_bytes", _fake_fetch_live_frame_bytes
    )
    # Device.create() always calls index_mutable_palettes(), which
    # defaults to a PaletteIndexStore at palette_index.DEFAULT_STORE_PATH
    # (~/.wled_conductor/palette_index.json) whenever a test doesn't pass
    # its own `palette_index_store=` kwarg. Redirect that default to a
    # per-test tmp_path instead of the real home directory -- otherwise
    # every test that calls Device.create() (nearly all of them) would
    # read and write the SAME real on-disk file, both polluting the
    # machine's actual ~/.wled_conductor and leaking cached
    # palette state between tests that happen to reuse the same fake IP
    # (and therefore the same deterministic fake MAC -- see _fake_mac()
    # above) across separate pytest runs.
    monkeypatch.setattr(
        "wled_conductor.palette_index.DEFAULT_STORE_PATH",
        tmp_path / ".wled_conductor" / "palette_index.json",
    )
    # Same for the device-facts store: every
    # successful set_layout() push writes ~/.wled_conductor/device_state.json
    # and every Device.create() reads it to seed active_layout, so without
    # this redirect tests would write the real file and seed from it. The
    # path is per-test, so separate Installation.create() calls within ONE
    # test share it -- a "fresh session" there sees the earlier push, like
    # a real kernel restart; pass device_state_path= for "nothing recorded".
    monkeypatch.setattr(
        "wled_conductor.device_state.DEFAULT_STORE_PATH",
        tmp_path / ".wled_conductor" / "device_state.json",
    )
    # ...and the synced preset and palette stores: sync_save() and
    # push_palette() write them.
    monkeypatch.setattr(
        "wled_conductor.preset_sync.DEFAULT_STORE_PATH",
        tmp_path / ".wled_conductor" / "synced_presets.json",
    )
    monkeypatch.setattr(
        "wled_conductor.palette_sync.DEFAULT_STORE_PATH",
        tmp_path / ".wled_conductor" / "synced_palettes.json",
    )
    # ...and the push log: every Installation.sync() appends to it.
    monkeypatch.setattr(
        "wled_conductor.push_log.DEFAULT_DIR", tmp_path / ".wled_conductor" / "push_log"
    )
    # ...and recordings: ViewStream.record() writes under it.
    monkeypatch.setattr(
        "wled_conductor.recording.DEFAULT_DIR", tmp_path / ".wled_conductor" / "recordings"
    )
    # ...and the installation config files: load()/
    # save_cfg()/persist=True default to ~/.wled_conductor/installations/.
    monkeypatch.setattr(
        "wled_conductor.config.DEFAULT_DIR", tmp_path / ".wled_conductor" / "installations"
    )
    yield FakeWLEDClient
    FakeWLEDClient.reset()