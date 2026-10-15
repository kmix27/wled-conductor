"""Device facts store: what set_layout() pushed to each controller, recorded on success and seeded
back at create()."""

import json
import os

import pytest

from wled_conductor._jsonfile import SchemaVersionError
from wled_conductor.boundary_finder import DeviceIdentity
from wled_conductor.device import Device
from wled_conductor.device_state import (
    SCHEMA_VERSION,
    AppliedLayout,
    DeviceStateStore,
    fingerprint,
)
from wled_conductor.installation import Installation
from wled_conductor.models import Segment
from wled_conductor.segment_diff import layout_command_fields

T0 = DeviceIdentity(mac="aabbccddeeff", ip="192.0.2.10", name="t0")
T1 = DeviceIdentity(mac="112233445566", ip="192.0.2.11", name="t1")
ENTRIES = [
    {"id": 0, **layout_command_fields("left", Segment(id=0, start=0, stop=50))},
    {"id": 1, **layout_command_fields("right", Segment(id=1, start=50, stop=100, rev=True))},
]

CFG = {
    "c0": {
        "ip": "10.0.2.10",
        "named_segments": {
            "halves": [
                ("left", Segment(id=0, start=0, stop=50)),
                ("right", Segment(id=1, start=50, stop=100, rev=True)),
            ],
            "whole": [("all", Segment(id=0, start=0, stop=100))],
        },
    },
}


# --- the store itself -----------------------------------------------------------


def test_record_and_read_back(tmp_path):
    store = DeviceStateStore(tmp_path / "ds.json")
    assert store.applied(T0) is None
    applied = AppliedLayout.new("halves", ENTRIES)

    store.record_applied(T0, applied)

    got = DeviceStateStore(tmp_path / "ds.json").applied(T0)
    assert got.layout == "halves" and got.source == "stored"
    assert list(got.entries) == ENTRIES
    assert got.fingerprint == fingerprint(ENTRIES) == applied.fingerprint
    assert got.at == applied.at
    data = json.loads((tmp_path / "ds.json").read_text())
    assert data["schema"] == SCHEMA_VERSION
    dev = data["devices"]["mac:aabbccddeeff"]
    assert (dev["ip"], dev["name"]) == ("192.0.2.10", "t0")
    assert dev["log"] == [
        {"at": applied.at, "layout": "halves", "fingerprint": applied.fingerprint, "segments": 2}
    ]


def test_fingerprint_ignores_key_order():
    shuffled = [dict(reversed(list(e.items()))) for e in ENTRIES]
    assert fingerprint(shuffled) == fingerprint(ENTRIES)
    assert fingerprint(ENTRIES[:1]) != fingerprint(ENTRIES)


def test_log_is_bounded_oldest_dropped(tmp_path):
    store = DeviceStateStore(tmp_path / "ds.json", log_limit=3)
    for i in range(5):
        store.record_applied(T0, AppliedLayout.new(f"l{i}", ENTRIES))
    assert [e["layout"] for e in store.log(T0)] == ["l2", "l3", "l4"]
    assert store.applied(T0).layout == "l4"


def test_two_store_objects_never_clobber_each_other(tmp_path):
    # re-read on every call: a second store object (another Device, another
    # kernel) writing after the first doesn't drop the first one's entry
    a = DeviceStateStore(tmp_path / "ds.json")
    b = DeviceStateStore(tmp_path / "ds.json")
    a.applied(T0)  # both "loaded" before either writes
    b.applied(T1)
    a.record_applied(T0, AppliedLayout.new("halves", ENTRIES))
    b.record_applied(T1, AppliedLayout.new("whole", ENTRIES[:1]))
    assert a.applied(T0).layout == "halves"
    assert a.applied(T1).layout == "whole"


def test_newer_schema_is_refused_and_left_untouched(tmp_path):
    path = tmp_path / "ds.json"
    raw = json.dumps({"schema": SCHEMA_VERSION + 1, "devices": {}, "future": True})
    path.write_text(raw)
    store = DeviceStateStore(path)
    with pytest.raises(SchemaVersionError):
        store.applied(T0)
    with pytest.raises(SchemaVersionError):
        store.record_applied(T0, AppliedLayout.new("halves", ENTRIES))
    assert path.read_text() == raw


def test_missing_schema_field_means_version_1(tmp_path):
    path = tmp_path / "ds.json"
    path.write_text(json.dumps({"devices": {T0.key: {"applied": AppliedLayout.new("x", ENTRIES).to_record()}}}))
    assert DeviceStateStore(path).applied(T0).layout == "x"


def test_failed_write_leaves_old_file_and_no_temp_files(tmp_path, monkeypatch):
    path = tmp_path / "ds.json"
    store = DeviceStateStore(path)
    store.record_applied(T0, AppliedLayout.new("halves", ENTRIES))
    before = path.read_text()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("wled_conductor._jsonfile.os.replace", boom)
    with pytest.raises(OSError):
        store.record_applied(T0, AppliedLayout.new("whole", ENTRIES))
    assert path.read_text() == before
    assert os.listdir(tmp_path) == ["ds.json"]


def test_applied_entries_round_trip_through_layout_command_fields():
    applied = AppliedLayout.new("halves", ENTRIES)
    for (name, seg), recorded in zip(applied.as_layout_entries(), ENTRIES):
        assert {"id": seg.id, **layout_command_fields(name, seg)} == recorded


# --- written by a successful set_layout() push ----------------------------------


async def test_successful_push_records_the_structure_sent(fake_wled, tmp_path):
    path = tmp_path / "ds.json"
    install = await Installation.create(CFG, device_state_path=path)
    # grow from 2 fake segments to... the same 2 ids, plus make id 1 new by
    # switching whole -> halves: halves' id 1 inherits appearance, which is
    # sent but must NOT be recorded (layouts are structure only)
    await install.set_layout("whole").sync()
    await install.set_layout("halves").sync()
    sent = next(s for s in install.c0.post_history[0]["seg"] if s["id"] == 1 and "start" in s)
    assert "fx" in sent  # inherited appearance went out on the new id (post_history is newest-first)

    applied = DeviceStateStore(path).applied(install.c0.device_identity)
    assert applied.layout == "halves"
    assert list(applied.entries) == ENTRIES
    assert install.c0.applied_layout.source == "session"
    assert install.c0.applied_layout.fingerprint == applied.fingerprint
    assert [e["layout"] for e in DeviceStateStore(path).log(install.c0.device_identity)] == ["whole", "halves"]
    assert json.loads(path.read_text())["devices"][install.c0.device_identity.key]["name"] == "c0"


async def test_failed_push_records_nothing(fake_wled, tmp_path):
    path = tmp_path / "ds.json"
    install = await Installation.create(CFG, device_state_path=path)
    await install.set_layout("halves").sync()
    before = path.read_text()
    applied_before = install.c0.applied_layout

    install.set_layout("whole")
    fake_wled._blobs["10.0.2.10"]["_fail_with"] = {"/json/state": RuntimeError("boom")}
    with pytest.raises(RuntimeError):
        await install.sync()

    assert path.read_text() == before
    assert install.c0.applied_layout is applied_before
    assert (install.c0.active_layout, install.c0.active_layout_source) == ("halves", "set_layout")


async def test_appearance_only_push_records_nothing(fake_wled, tmp_path):
    path = tmp_path / "ds.json"
    install = await Installation.create(CFG, device_state_path=path)
    await install.seg(fx=1).sync()
    assert not path.exists()
    await install.set_layout("halves").sync()
    before = path.read_text()
    await install.seg(fx=2).sync()
    assert path.read_text() == before


async def test_store_write_failure_warns_but_sync_succeeds(fake_wled, tmp_path, monkeypatch):
    install = await Installation.create(CFG, device_state_path=tmp_path / "ds.json")

    def boom(self, identity, applied):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(DeviceStateStore, "record_applied", boom)
    with pytest.warns(RuntimeWarning, match="recording it in"):
        await install.set_layout("halves").sync()
    assert install.c0.applied_layout.layout == "halves"  # still known this session
    assert len(fake_wled._blobs["10.0.2.10"]["state"]["seg"]) == 2  # the push happened


async def test_bare_device_without_a_store_keeps_it_in_memory(fake_wled, tmp_path):
    device = await Device.create("10.0.2.20", device_state_store=DeviceStateStore(tmp_path / "ds.json"))
    device._device_state_store = None  # e.g. a Device built by hand
    device.stage_layout([("a", Segment(id=0, start=0, stop=10))], maxseg=4, layout_name="solo")
    await device.update()
    assert device.applied_layout.layout == "solo"
    assert not (tmp_path / "ds.json").exists()


# --- read back at create() --------------------------------------------------------


async def test_create_loads_a_stored_layout_that_is_still_live(fake_wled, tmp_path):
    path = tmp_path / "ds.json"
    first = await Installation.create(CFG, device_state_path=path)
    await first.set_layout("halves").sync()

    fresh = await Installation.create(CFG, device_state_path=path)

    assert fresh.c0.active_layout == "halves"
    assert fresh.c0.active_layout_source == "verified"
    assert fresh.c0.applied_layout.source == "stored"
    assert list(fresh.c0.applied_layout.entries) == ENTRIES
    assert fresh.c0.post_history == []  # nothing pushed at create
    assert set(fresh.seg_idx) == {"left", "right"}
    assert fresh.curr_layout == "halves"


async def test_create_offsets_dont_block_the_stored_layout(fake_wled, tmp_path):
    path = tmp_path / "ds.json"
    first = await Installation.create(CFG, device_state_path=path)
    await first.set_layout("halves").offsets("global_stagger").sync()

    fresh = await Installation.create(CFG, device_state_path=path)
    assert fresh.c0.active_layout_source == "verified"


@pytest.mark.parametrize(
    "edit",
    [
        {"seg": [{"id": 0, "start": 0, "stop": 40}]},  # bounds moved
        {"seg": [{"id": 0, "n": "renamed"}]},  # renamed in the WLED app
        {"seg": [{"id": 2, "start": 100, "stop": 120}]},  # a segment added
    ],
    ids=["bounds", "name", "extra segment"],
)
async def test_create_leaves_a_stored_layout_that_isnt_live_report_only(fake_wled, tmp_path, edit):
    path = tmp_path / "ds.json"
    first = await Installation.create(CFG, device_state_path=path)
    await first.set_layout("halves").sync()
    await first.c0.post_state(edit)

    fresh = await Installation.create(CFG, device_state_path=path)
    assert fresh.c0.active_layout == "halves"
    assert fresh.c0.active_layout_source == "stored"
    assert fresh.seg_idx == {}
    assert fresh.curr_layout is None


async def test_create_sets_curr_layout_only_when_controllers_agree(fake_wled, tmp_path):
    cfg = {**CFG, "c1": {"ip": "10.0.2.11", "named_segments": CFG["c0"]["named_segments"]}}
    path = tmp_path / "ds.json"
    first = await Installation.create(cfg, device_state_path=path)
    await first.set_layout("halves", "c0").set_layout("whole", "c1").sync()

    fresh = await Installation.create(cfg, device_state_path=path)
    assert fresh.c0.active_layout_source == fresh.c1.active_layout_source == "verified"
    assert set(fresh.seg_idx) == {"left", "right", "all"}
    assert fresh.curr_layout is None


async def test_unreadable_store_warns_and_seeds_nothing(fake_wled, tmp_path):
    path = tmp_path / "ds.json"
    path.write_text("{not json")
    with pytest.warns(RuntimeWarning, match="couldn't read the device-facts store"):
        install = await Installation.create(CFG, device_state_path=path)
    assert install.c0.active_layout is None and install.c0.applied_layout is None


async def test_newer_schema_store_at_create_warns_and_is_not_overwritten(fake_wled, tmp_path):
    path = tmp_path / "ds.json"
    raw = json.dumps({"schema": SCHEMA_VERSION + 1, "devices": {}})
    path.write_text(raw)
    with pytest.warns(RuntimeWarning, match="newer version"):
        install = await Installation.create(CFG, device_state_path=path)
    with pytest.warns(RuntimeWarning, match="recording it in"):
        await install.set_layout("halves").sync()
    assert path.read_text() == raw
