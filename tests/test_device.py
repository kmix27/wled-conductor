import pytest

from wled_control.colors import Color
from wled_control.named_colors import Colors
from wled_control.device import Device, _json_response_complete
from wled_control.models import DevicePalettes, Segment
from wled_control.segment_diff import Verdict

from conftest import make_json_blob


NAMED = [
    ("string_00", Segment(id=0, start=0, stop=130, rev=False, mi=False)),
    ("string_01", Segment(id=1, start=130, stop=260, rev=False, mi=False)),
]


async def make_device(fake_wled, ip="10.0.0.1", named=None):
    d = await Device.create(ip)
    if named is not None:
        d.stage_layout(named, maxseg=d.maxseg)
        await d.update()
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


async def test_set_indexed_color_accepts_a_bare_colors_member(fake_wled):
    d = await make_device(fake_wled)
    d.state.seg[0].col = None
    d.set_primary_color(Colors.GREEN, seg_id=0)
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
    # device.palette_names (from the plain /json response) is a hardcoded
    # built-in-only list and never includes custom palettes -- this is the
    # only way to see them, and it's paginated, so exercise >1 page.
    ip = "10.0.0.60"
    fake_wled._blobs[ip] = make_json_blob(ip)
    # Properly-shaped gradient stops ([pos, r, g, b] per stop) -- Device.
    # create() now unconditionally builds DevicePalettes (see the 2026-
    # 08-25 PaletteIndexStore rework), which parses every id's raw stops
    # via Palette.__init__, so fixture data needs to be realistic here now
    # (previously this test only ever exercised the raw dict-merging in
    # fetch_custom_palette_data() directly, never DevicePalettes parsing).
    fake_wled._blobs[ip]["_palx_entries"] = {
        200: [[0, 255, 0, 0], [128, 0, 255, 0], [255, 0, 0, 255]],
        199: [[0, 0, 0, 255]],
        198: [[0, 10, 20, 30]],
    }
    fake_wled._blobs[ip]["_palx_per_page"] = 2  # force pagination across pages

    d = await Device.create(ip)
    data = await d.fetch_custom_palette_data()

    assert set(data.keys()) == {200, 199, 198}
    assert data[200] == [[0, 255, 0, 0], [128, 0, 255, 0], [255, 0, 0, 255]]
    assert data[199] == [[0, 0, 0, 255]]
    assert data[198] == [[0, 10, 20, 30]]


async def test_fetch_custom_palette_data_handles_no_custom_palettes(fake_wled):
    d = await make_device(fake_wled)  # no _palx_entries seeded
    data = await d.fetch_custom_palette_data()
    assert data == {}


async def test_create_now_builds_palettes_automatically(fake_wled):
    """Behavior change, 2026-08-25 (PaletteIndexStore rework, confirmed
    with the user): Device.create() now calls index_mutable_palettes()
    unconditionally, so .palettes/.palette_data are populated right after
    create() returns -- no separate opt-in build_palettes() call needed
    (though it, and index_mutable_palettes()/setup_palette_index()
    directly, still exist for an explicit re-index). This supersedes the
    old test_palettes_predefined_none_before_build_palettes, which
    asserted the opposite (the old, deliberately opt-in design)."""
    d = await make_device(fake_wled)
    assert d.palettes is not None
    assert isinstance(d.palettes, DevicePalettes)
    assert d.palette_data is not None


async def test_palettes_predefined_none_before_index_ever_runs(fake_wled):
    """.palettes/.palette_data are still pre-defined None in __init__
    itself (not an AttributeError) for a Device constructed directly
    rather than via create() -- e.g. an object built by hand in a test.
    create() is what actually populates them now; __init__ alone still
    doesn't."""
    ip = "10.0.0.61"
    fake_wled._blobs[ip] = make_json_blob(ip)
    blob = fake_wled._blobs[ip]
    d = Device(
        ip=ip,
        _base=blob,
        _fxdata=blob["fxdata"],
        _presets=blob["presets"],
    )
    assert d.palettes is None
    assert d.palette_data is None


async def test_build_palettes_wires_up_device_palettes(fake_wled):
    ip = "10.0.0.91"
    fake_wled._blobs[ip] = make_json_blob(ip)
    fake_wled._blobs[ip]["_palx_entries"] = {200: [[0, 255, 0, 0], [255, 0, 0, 255]]}

    d = await Device.create(ip)
    result = await d.build_palettes()

    assert isinstance(d.palettes, DevicePalettes)
    assert result is d.palettes
    assert d.palette_data == {200: [[0, 255, 0, 0], [255, 0, 0, 255]]}
    assert d.palettes._pal[200].name == "custom_0"


async def test_build_palettes_is_version_aware_for_pre_v16_firmware(fake_wled):
    """Integration coverage for the 2026-08-25 fix, end to end through
    Device.build_palettes() (not just DevicePalettes directly): on pre-16
    firmware, a custom palette sitting at a high id (255-down, not
    200-down) must still classify as 'custom' -- confirmed against real
    ESP8266/ESP32 hardware running pre-16 firmware, see
    wled-journal-2026-08-25-baseline-compat-fixes-designed.md. Must FAIL
    against the pre-fix code, which assumed 200-down customs / 201+
    usermod regardless of the firmware's actual version."""
    ip = "10.0.0.92"
    fake_wled._blobs[ip] = make_json_blob(ip)
    fake_wled._blobs[ip]["info"]["ver"] = "14.0.0"
    fake_wled._blobs[ip]["info"]["cpalcount"] = 2
    fake_wled._blobs[ip]["info"]["umpalcount"] = 0
    fake_wled._blobs[ip]["_palx_entries"] = {255: [[0, 255, 0, 0]], 254: [[0, 0, 255, 0]]}

    d = await Device.create(ip)
    await d.build_palettes()

    assert d.palettes._pal[255].ptype == "custom"
    assert d.palettes._pal[255].name == "custom_0"
    assert d.palettes._pal[254].ptype == "custom"
    assert d.palettes._pal[254].name == "custom_1"


async def test_create_fetches_eff_fxdata_and_presets(fake_wled):
    # Device.create() fetches /json, /json/fxdata, and /presets.json --
    # regression coverage for the 2026-08-14 change (previously only
    # /json was fetched). Since 2026-08-27 these are fetched sequentially,
    # in order, on one connection via _fetch_sequential (see _async.py) --
    # not concurrently -- but the resulting Device is built the same way.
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


# --- update(record_history=...) / snapshot() / restore() ---
#
# Added for interactive/iterative tools (Installation.ruler_sweep(),
# bisect_boundary(), boundary_slider()) that shouldn't leave their scratch
# work on Device's undo stack, and should be able to return to whatever
# was actually running before they were called (an effect, a different
# color, ...) rather than a hard-coded end state.


async def test_update_default_still_records_history(fake_wled):
    d = await make_device(fake_wled)
    history_before = len(d.state_history)
    d.bri(80)
    await d.update()
    assert len(d.state_history) == history_before + 1


async def test_update_record_history_false_skips_undo_stack(fake_wled):
    d = await make_device(fake_wled)
    history_before = len(d.state_history)
    d.bri(80)
    await d.update(record_history=False)
    assert len(d.state_history) == history_before
    assert d.state.bri == 80  # the command still gets sent either way


async def test_snapshot_matches_full_state_dict(fake_wled):
    d = await make_device(fake_wled)
    assert d.snapshot() == d.state.todict()


async def test_restore_brings_back_a_prior_snapshot_without_recording_history(fake_wled):
    d = await make_device(fake_wled)
    snapshot = d.snapshot()
    history_before = len(d.state_history)

    d.set_effect(9, seg_id=0).set_speed(150, seg_id=0)
    await d.update(record_history=False)
    assert d.state.seg[0].fx == 9
    assert d.state.seg[0].sx == 150

    await d.restore(snapshot)

    assert d.state.seg[0].fx == 0  # make_json_blob()'s default
    assert d.state.seg[0].sx == 128  # make_json_blob()'s default
    # restore() itself shouldn't land on the undo stack either.
    assert len(d.state_history) == history_before


# --- fetch_buses() / bus_for_index() ---
#
# Physical bus/output config, fetched from /json/cfg -- confirmed
# 2026-08-15 by reading WLED firmware source (wled00/json.cpp + cfg.cpp)
# that /json/cfg serves the same serializeConfig() output written to
# cfg.json on disk. This is the GPIO -> global-pixel-space mapping used to
# correctly scope BoundaryIndexStore records per physical string (see
# Installation.mark_boundary/get_boundaries in installation.py).


async def test_buses_not_populated_until_fetched(fake_wled):
    d = await make_device(fake_wled)
    assert d.buses is None


async def test_fetch_buses_parses_hw_led_ins(fake_wled):
    d = await make_device(fake_wled)
    buses = await d.fetch_buses()
    assert d.buses is buses
    assert len(buses) == 1  # make_json_blob()'s default: one bus, whole device
    assert buses[0].pin == (2,)
    assert buses[0].start == 0
    assert buses[0].len == 260  # n_seg=2 * seg_len=130, make_device()'s defaults
    assert buses[0].stop == 260


async def test_fetch_buses_parses_multiple_physical_strings(fake_wled):
    ip = "10.0.0.91"
    fake_wled._blobs[ip] = make_json_blob(
        ip,
        buses=[
            {"pin": [16], "start": 0, "len": 130, "order": 1, "rev": True},
            {"pin": [17], "start": 130, "len": 130, "order": 0, "rev": False},
        ],
    )
    d = await Device.create(ip)
    buses = await d.fetch_buses()

    assert [b.pin for b in buses] == [(16,), (17,)]
    assert buses[0].order == 1 and buses[0].rev is True
    assert buses[1].start == 130 and buses[1].rev is False


async def test_bus_for_index_resolves_the_correct_bus(fake_wled):
    ip = "10.0.0.92"
    fake_wled._blobs[ip] = make_json_blob(
        ip,
        buses=[
            {"pin": [16], "start": 0, "len": 130},
            {"pin": [17], "start": 130, "len": 130},
        ],
    )
    d = await Device.create(ip)
    await d.fetch_buses()

    assert d.bus_for_index(0).pin == (16,)
    assert d.bus_for_index(129).pin == (16,)
    assert d.bus_for_index(130).pin == (17,)
    assert d.bus_for_index(259).pin == (17,)


async def test_bus_for_index_raises_if_buses_not_fetched_yet(fake_wled):
    d = await make_device(fake_wled)
    with pytest.raises(RuntimeError, match="fetch_buses"):
        d.bus_for_index(0)


async def test_bus_for_index_raises_when_no_bus_covers_it(fake_wled):
    ip = "10.0.0.93"
    fake_wled._blobs[ip] = make_json_blob(ip, buses=[{"pin": [2], "start": 0, "len": 130}])
    d = await Device.create(ip)
    await d.fetch_buses()
    with pytest.raises(ValueError, match="no configured bus"):
        d.bus_for_index(999)


# --- stage_layout(): new segments inherit the running appearance ----------
#
# Bug report: after a set_layout() call that increases segment count (a
# fragmenting layout switch), the brand-new segment ids showed WLED's own
# built-in default (solid, orange) instead of whatever effect was actually
# running across the region being split -- confusing on a "naked"
# set_layout() with no appearance chained after it. A segment id that
# already existed keeps its diff geometry-only as before (WLED itself
# carries its running effect forward over the new range, which is why a
# *shrinking* layout switch always "just worked"); only ids with no live
# counterpart before this call get seeded, from whichever old segment's
# range they fall inside.

async def test_stage_layout_new_segments_inherit_appearance_from_split_segment(fake_wled):
    ip = "10.0.0.201"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130)
    d = await Device.create(ip)
    # simulate "whatever's currently running" on the sole starting segment
    d.state._seg_map[0].fx = 7
    d.state._seg_map[0].pal = 5
    d.state._seg_map[0].col = [[10, 20, 30], [0, 0, 0], [0, 0, 0]]
    d.state._seg_map[0].sx = 200
    d.state._seg_map[0].ix = 50

    entries = [
        ("trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False)),
        ("mid_branch", Segment(id=1, start=40, stop=80, rev=False, mi=False)),
        ("upper_branch", Segment(id=2, start=80, stop=130, rev=False, mi=False)),
    ]

    d.stage_layout(entries, maxseg=32)

    # id 0 already existed live -- untouched, geometry-only, same as
    # before this feature existed.
    assert d.state._seg_map[0].fx is None
    assert "fx" not in d.state._seg_map[0].tocommand()

    # ids 1 and 2 are brand new and both fall inside old id 0's live
    # [0, 130) range -- both inherit its appearance, and it's actually
    # part of the outgoing diff (tocommand()), not just set locally.
    for new_id in (1, 2):
        seg = d.state._seg_map[new_id]
        assert seg.fx == 7
        assert seg.pal == 5
        assert seg.col == [[10, 20, 30], [0, 0, 0], [0, 0, 0]]
        assert seg.sx == 200
        assert seg.ix == 50
        cmd = seg.tocommand()
        assert cmd["fx"] == 7
        assert cmd["pal"] == 5


async def test_stage_layout_inherit_appearance_false_leaves_wled_default(fake_wled):
    ip = "10.0.0.202"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130)
    d = await Device.create(ip)
    d.state._seg_map[0].fx = 7

    entries = [
        ("trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False)),
        ("mid_branch", Segment(id=1, start=40, stop=130, rev=False, mi=False)),
    ]

    d.stage_layout(entries, maxseg=32, inherit_appearance=False)

    assert d.state._seg_map[1].fx is None
    assert "fx" not in d.state._seg_map[1].tocommand()


async def test_stage_layout_only_copies_fields_the_source_actually_has(fake_wled):
    ip = "10.0.0.203"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130)
    d = await Device.create(ip)
    d.state._seg_map[0].fx = 7
    d.state._seg_map[0].pal = None  # explicitly unset, unlike the fixture default

    entries = [
        ("trunk", Segment(id=0, start=0, stop=40)),
        ("mid", Segment(id=1, start=40, stop=130)),
    ]

    d.stage_layout(entries, maxseg=32)

    assert d.state._seg_map[1].fx == 7
    assert d.state._seg_map[1].pal is None
    assert "pal" not in d.state._seg_map[1].tocommand()


async def test_stage_layout_new_segment_inherits_from_lowest_id_when_old_layout_overlapped(
    fake_wled,
):
    # An old layout that already had a base segment (id 0) plus an
    # overlay on top (id 1, higher id = compositing on top per WLED's own
    # bottom-to-top order) -- a new fragment whose start falls inside
    # both old ranges should inherit the base/primary layer's look, not
    # the overlay's, matching the id-order-is-z-order convention already
    # used elsewhere in this package.
    ip = "10.0.0.204"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130)
    d = await Device.create(ip)
    d.state._seg_map[0].fx = 7  # base/primary layer

    overlay = Segment(id=1, start=0, stop=130, bm=3)
    overlay.fx = 99
    d.state.seg.append(overlay)
    d.state._seg_map[1] = overlay
    d.n_seg = 2

    entries = [
        ("trunk", Segment(id=0, start=0, stop=40, rev=False, mi=False)),
        ("mid_branch", Segment(id=2, start=40, stop=80, rev=False, mi=False)),
    ]

    d.stage_layout(entries, maxseg=32)

    assert d.state._seg_map[2].fx == 7


def test_appearance_source_for_falls_back_to_max_overlap_when_none_contains_start():
    old = [Segment(id=0, start=0, stop=50), Segment(id=1, start=60, stop=100)]
    old[0].fx = 1
    old[1].fx = 2
    # starts at 55: outside both old ranges outright, but overlaps id 1's
    # [60, 100) range (55-90 overlaps 60-90 = 30px) more than id 0's
    # [0, 50) range (no overlap at all, 55 > 50).
    new = Segment(id=5, start=55, stop=90)

    source = Device._appearance_source_for(new, old)

    assert source is old[1]


def test_appearance_source_for_returns_none_when_nothing_overlaps():
    old = [Segment(id=0, start=0, stop=50)]
    new = Segment(id=1, start=200, stop=250)

    assert Device._appearance_source_for(new, old) is None


# --- 2026-08-27: regression coverage for the real ESP8266 KeyError
# (Device.__init__ crashing on self._base["palettes"]) -- the end-to-end
# Device.create() test comes first, then _json_response_complete()'s own
# isolated unit coverage below.

async def test_create_raises_invalid_response_error_when_json_is_incomplete(fake_wled):
    # The exact real-hardware failure this whole fix exists for: WLED can
    # silently truncate /json under heap pressure -- the request
    # "succeeds" (no exception at all), but the body is missing a key
    # Device.__init__ needs. Before this fix that reached __init__ and
    # crashed three frames away with a confusing KeyError; now
    # Device.create() itself raises a clear, specific
    # WLEDInvalidResponseError right after the fetch -- which also means
    # Installation._create_one()'s existing outer retry (see
    # test_installation.py) picks it up for free, with no inner retry
    # logic needed here.
    from wled import WLEDInvalidResponseError

    ip = "10.0.0.1"
    fake_wled._blobs[ip] = make_json_blob(ip)
    fake_wled._blobs[ip]["_json_override"] = {
        "state": {},
        "info": {},
        "effects": [],
        # "palettes" missing -- the exact shape seen on real hardware.
    }

    with pytest.raises(WLEDInvalidResponseError, match="missing expected keys"):
        await Device.create(ip)


def test_json_response_complete_accepts_a_full_response():
    assert _json_response_complete(
        {"state": {}, "info": {}, "effects": [], "palettes": []}
    )


def test_json_response_complete_rejects_a_response_missing_palettes():
    # The exact shape seen on real hardware: a truncated /json response
    # that dropped "palettes" (the last key WLED's firmware serializes
    # into the shared JsonDocument) without raising any exception.
    assert not _json_response_complete({"state": {}, "info": {}, "effects": []})


def test_json_response_complete_rejects_non_dict_and_none():
    assert not _json_response_complete(["not", "a", "dict"])
    assert not _json_response_complete(None)


# --- stage_layout(): layouts are structure only (roadmap item 14 Phase 0) --
#
# Bug: stage_layout() used to send only start/stop/rev/mi/n (+bm when the
# layout set one). WLED only updates fields present in a command, and its
# setGeometry() deliberately preserves grp/spc/of across a start/stop
# change, so a reused segment id kept whatever grouping/spacing/offset/
# blend mode a previous preset or look had left on it. Every structural
# field is now always sent -- the layout's own value, else WLED's firmware
# default (FX.h Segment constructor: grp 1, spc 0, of 0, rev/mi off, bm 0).
# Appearance fields set on a layout entry used to be dropped silently; they
# still aren't applied (layouts are structure only), but now warn.

import warnings as _warnings


def _layout_warnings(record):
    return [w for w in record if "layout entries carry fields" in str(w.message)]


async def test_stage_layout_resets_leftover_structural_fields_to_firmware_defaults(fake_wled):
    ip = "10.0.0.210"
    # a previous look left grouping/spacing/offset/blend mode on the live
    # segments -- exactly what a reused id used to keep after a switch.
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=130, seg_extra={"grp": 2, "spc": 1, "of": 5, "bm": 3, "rev": True}
    )
    d = await Device.create(ip)
    assert d.state._seg_map[0].grp == 2

    d.stage_layout(
        [
            ("trunk", Segment(id=0, start=0, stop=40)),
            ("branch", Segment(id=1, start=40, stop=130)),
        ],
        maxseg=32,
    )

    for seg_id in (0, 1):
        cmd = d.state._seg_map[seg_id].tocommand()
        assert {k: cmd[k] for k in ("rev", "mi", "grp", "spc", "of", "bm")} == {
            "rev": False, "mi": False, "grp": 1, "spc": 0, "of": 0, "bm": 0,
        }
        assert None not in cmd.values()  # never sends a bare null any more

    await d.update()
    live = fake_wled._blobs[ip]["state"]["seg"][0]
    assert (live["grp"], live["spc"], live["of"], live["bm"], live["rev"]) == (1, 0, 0, 0, False)


async def test_stage_layout_sends_the_layouts_own_structural_values(fake_wled):
    ip = "10.0.0.211"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130)
    d = await Device.create(ip)

    d.stage_layout(
        [("overlay", Segment(id=0, start=0, stop=130, rev=True, mi=True, grp=3, spc=2, of=7, bm=11))],
        maxseg=32,
    )

    cmd = d.state._seg_map[0].tocommand()
    assert {k: cmd[k] for k in ("rev", "mi", "grp", "spc", "of", "bm")} == {
        "rev": True, "mi": True, "grp": 3, "spc": 2, "of": 7, "bm": 11,
    }


async def test_stage_layout_2d_structural_fields_only_sent_when_set(fake_wled):
    ip = "10.0.0.212"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130)
    d = await Device.create(ip)

    d.stage_layout(
        [
            ("plain", Segment(id=0, start=0, stop=40)),
            ("flipped", Segment(id=1, start=40, stop=130, rY=True, startY=0, stopY=4)),
        ],
        maxseg=32,
    )

    plain = d.state._seg_map[0].tocommand()
    assert not {"startY", "stopY", "rY", "mY", "tp", "m12"} & plain.keys()
    flipped = d.state._seg_map[1].tocommand()
    assert (flipped["rY"], flipped["startY"], flipped["stopY"]) == (True, 0, 4)
    assert not {"mY", "tp", "m12"} & flipped.keys()


async def test_stage_layout_warns_about_appearance_fields_instead_of_dropping_silently(fake_wled):
    ip = "10.0.0.213"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=2, seg_len=65)
    d = await Device.create(ip)

    with pytest.warns(RuntimeWarning, match="layout entries carry fields") as record:
        d.stage_layout(
            [
                ("seg_0", Segment(id=0, start=0, stop=65, fx=0, bri=128)),
                ("seg_1", Segment(id=1, start=65, stop=130)),
            ],
            maxseg=32,
        )

    (msg,) = [str(w.message) for w in _layout_warnings(record)]
    assert "'seg_0': bri, fx" in msg  # dataclass field order
    assert "seg_1" not in msg  # clean entries aren't named
    # still structure only -- the appearance field isn't applied
    assert "fx" not in d.state._seg_map[0].tocommand()
    assert "bri" not in d.state._seg_map[0].tocommand()


async def test_stage_layout_warns_when_segment_n_disagrees_with_cfg_name(fake_wled):
    ip = "10.0.0.214"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=2, seg_len=65)
    d = await Device.create(ip)

    with pytest.warns(RuntimeWarning, match="layout entries carry fields") as record:
        d.stage_layout(
            [
                ("bottom", Segment(id=0, start=0, stop=65, n="bottom_seg")),
                ("top", Segment(id=1, start=65, stop=130, n="top")),  # agrees: fine
            ],
            maxseg=32,
        )

    (msg,) = [str(w.message) for w in _layout_warnings(record)]
    assert "n='bottom_seg' (CFG name 'bottom' is used instead)" in msg
    assert "'top'" not in msg
    assert d.state._seg_map[0].tocommand()["n"] == "bottom"
    assert d.state._seg_map[1].tocommand()["n"] == "top"


async def test_stage_layout_clean_entries_do_not_warn(fake_wled):
    ip = "10.0.0.215"
    fake_wled._blobs[ip] = make_json_blob(ip, n_seg=1, seg_len=130)
    d = await Device.create(ip)

    with _warnings.catch_warnings(record=True) as record:
        _warnings.simplefilter("always")
        d.stage_layout(
            [
                ("a", Segment(id=0, start=0, stop=40, rev=False, mi=False, bm=0)),
                ("b", Segment(id=1, start=40, stop=130, rev=False, mi=False, bm=3, grp=1)),
            ],
            maxseg=32,
        )

    assert _layout_warnings(record) == []


# --- roadmap item 14: fetch_live() / diff_context() / changes_since() ---


async def test_fetch_live_returns_json_without_touching_local_state(fake_wled):
    d = await make_device(fake_wled, ip="10.0.2.1")
    fake_wled._blobs["10.0.2.1"]["state"]["seg"][0]["fx"] = 2
    before = d.state.todict()
    base = await d.fetch_live()
    assert base["state"]["seg"][0]["fx"] == 2
    assert d.state.todict() == before


async def test_fetch_live_raises_on_truncated_response(fake_wled):
    from wled import WLEDInvalidResponseError

    d = await make_device(fake_wled, ip="10.0.2.2")
    fake_wled._blobs["10.0.2.2"]["_json_override"] = {"state": {}}
    with pytest.raises(WLEDInvalidResponseError):
        await d.fetch_live()


async def test_diff_context_reads_version_palettes_and_seglc_from_one_response(fake_wled):
    ip = "10.0.2.3"
    fake_wled._blobs[ip] = make_json_blob(ip)
    blob = fake_wled._blobs[ip]
    blob["info"].update({"ver": "0.14.4", "arch": "esp32", "cpalcount": 1})
    blob["info"]["leds"]["seglc"] = [1, 7]
    d = await Device.create(ip)
    ctx = d.diff_context(await d.fetch_live())
    assert ctx.version == (0, 14, 4) and ctx.name_max_len == 64
    assert ctx.seg_lc == {0: 1, 1: 7}
    assert ctx.mutable_palettes == {255: "custom"}  # pre-16: customs count down from 255
    assert ctx.effects[0]["name"] == "Solid"
    assert d.diff_context().seg_lc == {}  # cached info's seglc isn't trusted


async def test_changes_since_reports_edits_made_outside_wled_control(fake_wled):
    d = await make_device(fake_wled, ip="10.0.2.4")
    seg0 = fake_wled._blobs["10.0.2.4"]["state"]["seg"][0]
    seg0["fx"] = 2          # Breathe: uses sx/ix, slots 0-1, palette
    seg0["pal"] = 4
    seg0["rev"] = True
    fake_wled._blobs["10.0.2.4"]["state"]["bri"] = 10

    changes = await d.changes_since()

    assert changes.segments[0]["fx"].verdict is Verdict.DRIFT
    assert changes.segments[0]["pal"].verdict is Verdict.INFO  # changed along with the effect
    assert changes.segments[0]["rev"].verdict is Verdict.DRIFT
    assert [r.field for r in changes.state] == ["bri"]
    assert changes.segments[1].equal
    assert "before -> live" in changes.summary()


async def test_changes_since_gates_parameters_by_the_running_effect(fake_wled):
    d = await make_device(fake_wled, ip="10.0.2.5")
    d.state.seg[0].fx = 1  # Blink (sx/ix only) is what wled_control last saw
    fake_wled._blobs["10.0.2.5"]["state"]["seg"][0].update({"fx": 1, "sx": 5, "c1": 99})
    changes = await d.changes_since()
    seg = changes.segments[0]
    assert seg["sx"].verdict is Verdict.DRIFT
    assert seg["c1"].verdict is Verdict.IGNORE


async def test_changes_since_snapshot_and_staged_guard(fake_wled):
    d = await make_device(fake_wled, ip="10.0.2.6")
    snap = d.snapshot()
    fake_wled._blobs["10.0.2.6"]["state"]["seg"][1]["on"] = False
    changes = await d.changes_since(snap)
    assert changes.segments[1]["on"].verdict is Verdict.INFO

    d.stage_layout([("a", Segment(id=0, start=0, stop=10))], maxseg=d.maxseg)
    with pytest.raises(RuntimeError, match="staged but not synced"):
        await d.changes_since()
    assert (await d.changes_since(snap)).removed == ()  # explicit snapshot still works
