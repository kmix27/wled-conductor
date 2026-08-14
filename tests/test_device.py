import pytest

from wled_control.colors import Color, Colors
from wled_control.device import Device
from wled_control.models import Segment

from conftest import make_json_blob


NAMED = [
    ("string_00", Segment(id=0, start=0, stop=130, rev=False, mi=False)),
    ("string_01", Segment(id=1, start=130, stop=260, rev=False, mi=False)),
]


async def make_device(fake_wled, ip="10.0.0.1", named=None):
    d = await Device.create(ip)
    if named is not None:
        await d.make_named_segs(named)
    return d


async def test_create_populates_state_and_effects(fake_wled):
    d = await make_device(fake_wled)
    assert d.n_seg == 2
    assert "Solid" in d.effects
    assert d.state.seg[0].bri == 255


async def test_reverse_and_unreverse(fake_wled):
    # Regression test: unreverse() used to set rev=True (a no-op duplicate
    # of reverse()) instead of rev=False.
    d = await make_device(fake_wled)
    d.reverse(0)
    assert d.state.seg[0].rev is True
    d.unreverse(0)
    assert d.state.seg[0].rev is False


async def test_set_effect_pal_speed_no_longer_crash(fake_wled):
    # Regression test: these methods didn't exist on Device at all, so
    # Installation.sync_eff/sync_pal/sync_speed raised AttributeError.
    d = await make_device(fake_wled)
    d.set_effect(5, seg_id=0)
    d.set_pal(3, seg_id=0)
    d.set_speed(200, seg_id=0)
    cmd = d.state.tocommand()
    (seg_cmd,) = cmd["seg"]
    assert seg_cmd["fx"] == 5
    assert seg_cmd["pal"] == 3
    assert seg_cmd["sx"] == 200


async def test_illuminate_index_default_targets_single_segment(fake_wled):
    d = await make_device(fake_wled)
    d.illuminate_index(12, Colors.RED.value)  # default seg_id=0
    cmd = d.state.tocommand()
    (seg_cmd,) = cmd["seg"]
    assert seg_cmd["id"] == 0
    assert seg_cmd["i"] == [12, [255, 0, 0]]


async def test_illuminate_index_none_targets_all_segments_same_encoding(fake_wled):
    # Regression test: the seg_id=None branch used to encode the color as a
    # hex string while the single-segment branch used an RGB list.
    d = await make_device(fake_wled)
    d.illuminate_index(12, Colors.RED.value, seg_id=None)
    cmd = d.state.tocommand()
    for seg_cmd in cmd["seg"]:
        assert seg_cmd["i"] == [12, [255, 0, 0]]


async def test_named_segment_addressing(fake_wled):
    d = await make_device(fake_wled, named=NAMED)
    d.set_seg_kwargs("string_01", bri=50)
    cmd = d.state.tocommand()
    (seg_cmd,) = cmd["seg"]
    assert seg_cmd["id"] == 1
    assert seg_cmd["bri"] == 50


async def test_set_indexed_color_handles_missing_col(fake_wled):
    d = await make_device(fake_wled)
    d.state.seg[0].col = None
    d.set_primary_color(Colors.GREEN.value, seg_id=0)
    cmd = d.state.tocommand()
    (seg_cmd,) = cmd["seg"]
    assert seg_cmd["col"][0] == [0, 255, 0]


async def test_set_all_black(fake_wled):
    d = await make_device(fake_wled)
    d.set_all_black(seg_id=0)
    cmd = d.state.tocommand()
    (seg_cmd,) = cmd["seg"]
    assert seg_cmd["col"] == [[0, 0, 0], [0, 0, 0], [0, 0, 0]]


async def test_fetch_custom_palette_data_pages_through_palx(fake_wled):
    # device.palettes (from the plain /json response) is a hardcoded
    # built-in-only list and never includes custom palettes -- this is the
    # only way to see them, and it's paginated, so exercise >1 page.
    ip = "10.0.0.60"
    fake_wled._blobs[ip] = make_json_blob(ip)
    fake_wled._blobs[ip]["_palx_entries"] = {
        200: [0, 255, 0, 0, 128, 0, 255, 0, 255, 0, 0, 255],
        199: [0, 0, 0, 255],
        198: [0, 10, 20, 30],
    }
    fake_wled._blobs[ip]["_palx_per_page"] = 2  # force pagination across pages

    d = await Device.create(ip)
    data = await d.fetch_custom_palette_data()

    assert set(data.keys()) == {200, 199, 198}
    assert data[200] == [0, 255, 0, 0, 128, 0, 255, 0, 255, 0, 0, 255]
    assert data[199] == [0, 0, 0, 255]
    assert data[198] == [0, 10, 20, 30]


async def test_fetch_custom_palette_data_handles_no_custom_palettes(fake_wled):
    d = await make_device(fake_wled)  # no _palx_entries seeded
    data = await d.fetch_custom_palette_data()
    assert data == {}


async def test_create_fetches_eff_fxdata_and_presets(fake_wled):
    # Device.create() now fetches /json/eff, /json/fxdata, and /presets.json
    # alongside /json, concurrently via _fetch_concurrent -- regression
    # coverage for the 2026-08-14 change (previously only /json was fetched).
    d = await make_device(fake_wled)
    assert d.effects == ["Solid", "Blink", "Breathe"]
    assert d.fxdata == ["", "!,!;;;1", "!,!;!;!;1"]
    assert d._raw_presets == {
        "1": {"n": "Warm White", "on": True, "bri": 200},
        "2": {"n": "Party", "on": True, "bri": 255},
    }


async def test_effects_metadata_parsed_from_effects_and_fxdata(fake_wled):
    d = await make_device(fake_wled)
    assert set(d._effects_metadata.keys()) == {0, 1, 2}
    assert d._effects_metadata[0]["name"] == "Solid"
    assert d._effects_metadata[0]["params"] == {}
    blink = d._effects_metadata[1]
    assert blink["name"] == "Blink"
    assert "sx" in blink["params"] and "ix" in blink["params"]


async def test_create_survives_newer_firmware_fields(fake_wled):
    # End-to-end regression test for the reported crash: connecting to a
    # controller running WLED 0.16.1 (which added a top-level "bs" field to
    # /json/state) used to raise TypeError on the spot. It's now a modeled
    # field, and any *still*-unmodeled field degrades to a warning instead
    # of blocking the connection entirely.
    ip = "10.0.0.99"
    fake_wled._blobs[ip] = make_json_blob(
        ip,
        state_extra={"bs": 2, "yet_another_future_field": "x"},
        seg_extra={"startY": 0, "stopY": 5},
    )
    with pytest.warns(UserWarning):
        d = await Device.create(ip)
    assert d.state.bs == 2
    assert d.state._unknown == {"yet_another_future_field": "x"}
    assert d.state.seg[0].startY == 0
    assert d.state.seg[0].stopY == 5


async def test_presets_builds_state_objects(fake_wled):
    # Roadmap item 1 follow-up: Device._raw_presets holds the raw JSON
    # (see test_create_fetches_eff_fxdata_and_presets above); Device.presets
    # is the same data run through State.presets_from_json() as typed
    # objects -- the typed form is the primary attribute, matching how
    # Device.state is already typed rather than raw.
    d = await make_device(fake_wled)
    assert set(d.presets.keys()) == {1, 2}
    assert d.presets[1].n == "Warm White"
    assert d.presets[1].bri == 200
    assert d.presets[2].n == "Party"


async def test_presets_skips_reserved_slot_and_handles_playlist(fake_wled):
    ip = "10.0.0.70"
    fake_wled._blobs[ip] = make_json_blob(ip)
    fake_wled._blobs[ip]["presets"] = {
        "0": {},
        "1": {"n": "Warm White", "ql": "WW", "on": True, "bri": 200},
        "5": {
            "n": "Evening Cycle",
            "playlist": {
                "ps": [1, 2],
                "dur": [100, 100],
                "transition": [7, 7],
                "repeat": 0,
                "end": 0,
            },
        },
    }
    d = await Device.create(ip)
    assert set(d.presets.keys()) == {1, 5}
    assert d.presets[1].ql == "WW"
    assert d.presets[5].is_playlist is True
