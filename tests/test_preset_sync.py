import warnings

import pytest

from wled_conductor.installation import Installation
from wled_conductor.models import Segment
from wled_conductor.preset_sync import SyncedPresetStore
from conftest import make_json_blob


# Two controllers sharing one installation. Each gets the default
# make_json_blob() presets (ids 1 and 2 populated), so preset ids 3-250
# are free on both out of the box.
FAKE_INSTALL = {
    "c0": {
        "ip": "10.0.2.10",
        "named_segments": {
            "main": [
                ("post_left", Segment(id=0, start=0, stop=50, rev=False, mi=False)),
                ("post_right", Segment(id=1, start=50, stop=100, rev=False, mi=False)),
            ],
        },
    },
    "c1": {
        "ip": "10.0.2.11",
        "named_segments": {
            "main": [
                ("eave_south", Segment(id=0, start=0, stop=80, rev=False, mi=False)),
                ("eave_north", Segment(id=1, start=80, stop=150, rev=False, mi=False)),
            ],
        },
    },
}


async def create_installation(cfg, layout="main", **kwargs):
    """create() plus applying ``layout`` on every controller, so
    ``curr_layout`` is set (sync_save's ``prepend_layout=True`` default
    needs it) and segments are live."""
    install = await Installation.create(cfg, **kwargs)
    await install.set_layout(layout).sync()
    return install


def _occupy_presets(fake_wled, ips, ids):
    """Pre-populate preset ids on every given ip's blob, before
    Installation.create() reads them -- Device._available_preset_slots is
    only computed once, at create time."""
    for ip in ips:
        blob = fake_wled._blobs.setdefault(ip, make_json_blob(ip))
        for i in ids:
            blob["presets"][str(i)] = {"n": f"existing {i}", "on": True}


# --- validation -------------------------------------------------------------

async def test_sync_save_unknown_ctrl_name_raises_keyerror(fake_wled):
    install = await create_installation(FAKE_INSTALL, synced_preset_store_path="/tmp/nope.json")
    with pytest.raises(KeyError, match="c9"):
        await install.sync_save("shimmer", ctrl_names=["c9"])


async def test_sync_save_empty_ctrl_names_raises_valueerror(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    with pytest.raises(ValueError, match="empty"):
        await install.sync_save("shimmer", ctrl_names=[])


@pytest.mark.parametrize("bad_id", [0, 251])
async def test_sync_save_invalid_single_id_raises_valueerror(fake_wled, tmp_path, bad_id):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    with pytest.raises(ValueError, match="1-250"):
        await install.sync_save("shimmer", id=bad_id)


@pytest.mark.parametrize("bad_range", [(5, 5), (5, 3), (1, 252)])
async def test_sync_save_invalid_range_raises_valueerror(fake_wled, tmp_path, bad_range):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    with pytest.raises(ValueError, match="range"):
        await install.sync_save("shimmer", id=bad_range)


async def test_sync_save_overwrite_without_id_raises_valueerror(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    with pytest.raises(ValueError, match="overwrite=True needs"):
        await install.sync_save("shimmer", overwrite=True)


async def test_sync_save_prepend_layout_without_staged_layout_raises_valueerror(
    fake_wled, tmp_path
):
    install = await Installation.create(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    with pytest.raises(ValueError, match="no layout is currently staged"):
        await install.sync_save("shimmer")


async def test_sync_save_name_too_long_raises_valueerror(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    long_name = "x" * 40
    with pytest.raises(ValueError, match="32-byte"):
        await install.sync_save(long_name, prepend_layout=False)


# --- basic saving behavior ---------------------------------------------------

async def test_sync_save_writes_to_all_targets_and_records_in_store(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, prepend_layout=False)

    for name in ("c0", "c1"):
        dev = install._ctrl[name]
        assert dev.presets[10].n == "shimmer"

    recorded = install._synced_presets.devices_for(10)
    assert set(recorded) == {
        install.identity_by_ctrl["c0"].key,
        install.identity_by_ctrl["c1"].key,
    }
    assert all(e["name"] == "shimmer" for e in recorded.values())


async def test_sync_save_prepend_layout_true_prefixes_name(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10)
    assert install._ctrl["c0"].presets[10].n == "main:shimmer"


async def test_sync_save_prepend_layout_false_uses_raw_name(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, prepend_layout=False)
    assert install._ctrl["c0"].presets[10].n == "shimmer"


async def test_sync_save_explicit_id_populated_elsewhere_without_overwrite_raises(
    fake_wled, tmp_path
):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    with pytest.raises(ValueError, match="already in use"):
        await install.sync_save("shimmer", id=1, prepend_layout=False)  # seeded by default


async def test_sync_save_explicit_id_populated_elsewhere_with_overwrite_succeeds(
    fake_wled, tmp_path
):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=1, overwrite=True, prepend_layout=False)
    assert install._ctrl["c0"].presets[1].n == "shimmer"
    assert install._ctrl["c1"].presets[1].n == "shimmer"


async def test_sync_save_no_id_picks_lowest_free_across_targets(fake_wled, tmp_path):
    # ids 3 and 4 already occupied on c0 only -- 3/250 free intersection
    # across both ctrls still starts at 5.
    _occupy_presets(fake_wled, ["10.0.2.10"], [3, 4])
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", prepend_layout=False)
    assert install._ctrl["c0"].presets[5].n == "shimmer"


async def test_sync_save_range_picks_lowest_free_id_in_range(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=(10, 20), prepend_layout=False)
    assert install._ctrl["c0"].presets[10].n == "shimmer"


async def test_sync_save_range_exhausted_raises_valueerror(fake_wled, tmp_path):
    _occupy_presets(fake_wled, ["10.0.2.10", "10.0.2.11"], [3, 4])
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    with pytest.raises(ValueError, match="No preset id free"):
        await install.sync_save("shimmer", id=(3, 5), prepend_layout=False)


async def test_sync_save_range_fills_forward_when_wled_defers_the_write(
    fake_wled, tmp_path
):
    # WLED writes a psave from its main loop, after the POST returns, so
    # the /presets.json read right after a save can still show the old file.
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    for ip in ("10.0.2.10", "10.0.2.11"):
        fake_wled._blobs[ip]["_deferred_psave"] = True
    await install.sync_save("a", id=(5, 8), prepend_layout=False)
    await install.sync_save("b", id=(5, 8), prepend_layout=False)
    for name in ("c0", "c1"):
        assert install._ctrl[name].presets[5].n == "a"
        assert install._ctrl[name].presets[6].n == "b"


async def test_sync_save_range_skips_ids_already_synced(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    install._synced_presets.mark_synced(
        5, "a", [install.identity_by_ctrl[n].key for n in ("c0", "c1")], {}
    )
    await install.sync_save("b", id=(5, 8), prepend_layout=False)
    assert install._ctrl["c0"].presets[6].n == "b"


async def test_sync_save_overwrite_range_fills_forward(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("a", id=(5, 8), overwrite=True, prepend_layout=False)
    await install.sync_save("b", id=(5, 8), overwrite=True, prepend_layout=False)
    assert install._ctrl["c0"].presets[5].n == "a"
    assert install._ctrl["c0"].presets[6].n == "b"


async def test_sync_save_overwrite_range_all_synced_raises_valueerror(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("a", id=(5, 7), overwrite=True, prepend_layout=False)
    await install.sync_save("b", id=(5, 7), overwrite=True, prepend_layout=False)
    with pytest.raises(ValueError, match="already Installation-synced"):
        await install.sync_save("c", id=(5, 7), overwrite=True, prepend_layout=False)


async def test_sync_save_ctrl_names_subset_only_writes_targeted_controllers(
    fake_wled, tmp_path
):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, ctrl_names=["c0"], prepend_layout=False)
    assert install._ctrl["c0"].presets.get(10) is not None
    assert install._ctrl["c1"].presets.get(10) is None
    recorded = install._synced_presets.devices_for(10)
    assert set(recorded) == {install.identity_by_ctrl["c0"].key}


async def test_sync_save_backfill_preserves_other_devices_record(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, ctrl_names=["c0"], prepend_layout=False)
    before = install._synced_presets.devices_for(10)[install.identity_by_ctrl["c0"].key]

    assert install.sync_coverage() == {10: ["c1"]}

    await install.sync_save(
        "shimmer", id=10, overwrite=True, ctrl_names=["c1"], prepend_layout=False
    )
    assert install._ctrl["c1"].presets[10].n == "shimmer"
    assert install.sync_coverage() == {}
    after = install._synced_presets.devices_for(10)[install.identity_by_ctrl["c0"].key]
    assert after == before  # c0's own record untouched by the c1-only backfill


async def test_sync_save_stale_name_on_untargeted_controller_warns(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, prepend_layout=False)
    with pytest.warns(RuntimeWarning, match="doesn't target"):
        await install.sync_save(
            "different", id=10, overwrite=True, ctrl_names=["c0"], prepend_layout=False
        )


async def test_sync_save_mismatched_stored_name_warns(fake_wled, monkeypatch, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    dev = install._ctrl["c0"]
    real_update_presets = type(dev)._update_presets

    async def fake_update_presets(self):
        await real_update_presets(self)
        if 10 in self.presets:
            self.presets[10].n = "mangled"

    monkeypatch.setattr(type(dev), "_update_presets", fake_update_presets)
    monkeypatch.setattr("wled_conductor.device._PSAVE_TIMEOUT", 0.1)
    with pytest.warns(RuntimeWarning, match="didn't show up as 'shimmer'"):
        await install.sync_save("shimmer", id=10, ctrl_names=["c0"], prepend_layout=False)


async def test_sync_save_presyncs_a_staged_preset_load_first(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    dev = install._ctrl["c0"]
    install.state(ps=1)  # staged, not pushed
    before = len(dev.post_history)
    await install.sync_save("shimmer", id=10, prepend_layout=False)
    # One push for the presync (ps=1), one for the psave itself.
    # post_history is newest-first, so [0] is the save and [1] the presync.
    assert len(dev.post_history) - before == 2
    assert dev.post_history[1].get("ps") == 1


async def test_sync_save_no_presync_when_nothing_staged(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    dev = install._ctrl["c0"]
    before = len(dev.post_history)
    await install.sync_save("shimmer", id=10, prepend_layout=False)
    assert len(dev.post_history) - before == 1


# --- sync_coverage() ---------------------------------------------------------

async def test_sync_coverage_reports_missing_controllers(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, ctrl_names=["c0"], prepend_layout=False)
    assert install.sync_coverage() == {10: ["c1"]}


async def test_sync_coverage_omits_fully_covered_ids(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, prepend_layout=False)
    assert install.sync_coverage() == {}


# --- clear_synced_store() ----------------------------------------------------

async def test_clear_synced_store_single_id(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("shimmer", id=10, prepend_layout=False)
    install.clear_synced_store(10)
    assert install._synced_presets.devices_for(10) == {}
    # Freed from the synced store's bookkeeping, even though the preset
    # itself is still written on-device -- overwrite is required to reuse it.
    await install.sync_save("again", id=10, overwrite=True, prepend_layout=False)
    assert install._ctrl["c0"].presets[10].n == "again"


async def test_clear_synced_store_range(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("a", id=(5, 8), overwrite=True, prepend_layout=False)
    await install.sync_save("b", id=(5, 8), overwrite=True, prepend_layout=False)
    install.clear_synced_store((5, 8))
    assert install._synced_presets.all_ids() == []


# --- two installations sharing one store file ----------------------------------

# Different controllers (so different hardware identities) from FAKE_INSTALL.
OTHER_INSTALL = {
    "d0": {
        "ip": "10.0.3.10",
        "named_segments": {
            "main": [("arch", Segment(id=0, start=0, stop=60, rev=False, mi=False))],
        },
    },
    "d1": {
        "ip": "10.0.3.11",
        "named_segments": {
            "main": [("rail", Segment(id=0, start=0, stop=90, rev=False, mi=False))],
        },
    },
}


async def _two_installations(tmp_path):
    """Two installations of different controllers, both open on one store file."""
    path = tmp_path / "synced.json"
    first = await create_installation(FAKE_INSTALL, synced_preset_store_path=path)
    other = await create_installation(OTHER_INSTALL, synced_preset_store_path=path)
    return first, other, path


async def _after_first_saves(tmp_path):
    """FAKE_INSTALL saves "shimmer" at id 10, then OTHER_INSTALL opens the store."""
    path = tmp_path / "synced.json"
    first = await create_installation(FAKE_INSTALL, synced_preset_store_path=path)
    await first.sync_save("shimmer", id=10, prepend_layout=False)
    other = await create_installation(OTHER_INSTALL, synced_preset_store_path=path)
    return first, other, path


async def test_sync_save_does_not_warn_about_another_installations_name(fake_wled, tmp_path):
    first, other, _ = await _after_first_saves(tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await other.sync_save("fire", id=10, prepend_layout=False)


async def test_sync_save_range_ignores_ids_synced_by_another_installation(fake_wled, tmp_path):
    first, other, _ = await _after_first_saves(tmp_path)
    await other.sync_save("fire", id=(10, 12), prepend_layout=False)
    assert other._ctrl["d0"].presets[10].n == "fire"


async def test_sync_save_overwrite_range_ignores_ids_synced_by_another_installation(
    fake_wled, tmp_path
):
    first, other, _ = await _after_first_saves(tmp_path)
    await other.sync_save("fire", id=(10, 12), overwrite=True, prepend_layout=False)
    assert other._ctrl["d0"].presets[10].n == "fire"


async def test_sync_coverage_ignores_another_installations_presets(fake_wled, tmp_path):
    first, other, _ = await _after_first_saves(tmp_path)
    assert other.sync_coverage() == {}


async def test_clear_synced_store_keeps_another_installations_records(fake_wled, tmp_path):
    first, other, path = await _after_first_saves(tmp_path)
    await other.sync_save("fire", id=10, prepend_layout=False)
    other.clear_synced_store(10)
    on_disk = SyncedPresetStore(path).devices_for(10)
    assert set(on_disk) == {first.identity_by_ctrl[n].key for n in ("c0", "c1")}


async def test_sync_save_keeps_records_another_installation_wrote_since_create(
    fake_wled, tmp_path
):
    first, other, path = await _two_installations(tmp_path)
    await first.sync_save("shimmer", id=10, prepend_layout=False)
    await other.sync_save("fire", id=20, prepend_layout=False)
    on_disk = SyncedPresetStore(path)
    assert set(on_disk.devices_for(10)) == {first.identity_by_ctrl[n].key for n in ("c0", "c1")}
    assert set(on_disk.devices_for(20)) == {other.identity_by_ctrl[n].key for n in ("d0", "d1")}


async def test_default_stores_stay_out_of_the_real_home_directory(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL)
    assert install._synced_presets.path.is_relative_to(tmp_path)
    assert install._synced_palettes.path.is_relative_to(tmp_path)


# --- SyncedPresetStore ---------------------------------------------------------

def test_store_reads_filtered_to_given_devices(tmp_path):
    store = SyncedPresetStore(tmp_path / "synced.json")
    store.mark_synced(5, "a", ["mac:aaa", "mac:bbb"])
    store.mark_synced(6, "b", ["mac:ccc"])
    assert store.devices_for(5, ["mac:aaa", "mac:ccc"]).keys() == {"mac:aaa"}
    assert store.is_synced(6)
    assert not store.is_synced(6, ["mac:aaa"])
    assert store.all_ids(["mac:aaa"]) == [5]
    assert store.all_ids() == [5, 6]


def test_store_clear_for_given_devices_keeps_the_others(tmp_path):
    store = SyncedPresetStore(tmp_path / "synced.json")
    store.mark_synced(5, "a", ["mac:aaa", "mac:bbb"])
    store.mark_synced(6, "b", ["mac:aaa"])
    store.clear([5, 6], ["mac:aaa"])
    assert store.devices_for(5).keys() == {"mac:bbb"}
    assert store.all_ids() == [5]


def test_store_writes_keep_another_stores_writes(tmp_path):
    path = tmp_path / "synced.json"
    one, two = SyncedPresetStore(path), SyncedPresetStore(path)
    one.mark_synced(5, "a", ["mac:aaa"])
    two.mark_synced(6, "b", ["mac:bbb"])
    two.clear([7])
    assert SyncedPresetStore(path).all_ids() == [5, 6]


# --- the layout a synced preset carries ---------------------------------------

TWO_LAYOUTS = {
    "c0": {
        "ip": "10.0.2.10",
        "named_segments": {
            "main": FAKE_INSTALL["c0"]["named_segments"]["main"],
            "whole": [("posts", Segment(id=0, start=0, stop=100, rev=False, mi=False), {"posts"})],
        },
    },
    "c1": {
        "ip": "10.0.2.11",
        "named_segments": {
            "main": FAKE_INSTALL["c1"]["named_segments"]["main"],
            "whole": [("eaves", Segment(id=0, start=0, stop=150, rev=False, mi=False))],
        },
    },
}


async def test_sync_save_records_each_controllers_layout(fake_wled, tmp_path):
    install = await create_installation(
        TWO_LAYOUTS, layout="whole", synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("glow", id=10)
    recorded = install._synced_presets.devices_for(10)
    c0 = recorded[install.identity_by_ctrl["c0"].key]["layout"]
    assert c0["layout"] == "whole"
    assert [(e["n"], e["start"], e["stop"]) for e in c0["entries"]] == [("posts", 0, 100)]


async def test_sync_save_without_segment_bounds_records_no_layout(fake_wled, tmp_path):
    install = await create_installation(
        TWO_LAYOUTS, layout="whole", synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("glow", id=10, save_segment_bounds=False)
    assert all("layout" not in e for e in install._synced_presets.devices_for(10).values())


async def test_sync_save_skips_layout_when_live_geometry_drifted(fake_wled, tmp_path):
    install = await create_installation(
        TWO_LAYOUTS, layout="whole", synced_preset_store_path=tmp_path / "synced.json"
    )
    await install._ctrl["c0"].post_state({"seg": [{"id": 0, "start": 0, "stop": 60}]})
    with pytest.warns(RuntimeWarning, match="live segments don't match layout 'whole'"):
        await install.sync_save("glow", id=10)
    recorded = install._synced_presets.devices_for(10)
    assert "layout" not in recorded[install.identity_by_ctrl["c0"].key]
    assert recorded[install.identity_by_ctrl["c1"].key]["layout"]["layout"] == "whole"


async def test_loading_a_synced_preset_adopts_its_layout(fake_wled, tmp_path):
    store = tmp_path / "synced.json"
    install = await create_installation(
        TWO_LAYOUTS, layout="whole", synced_preset_store_path=store
    )
    await install.sync_save("glow", id=10)
    await install.set_layout("main").sync()

    # A fresh session: nothing staged, so only the preset can say what's live.
    fresh = await Installation.create(TWO_LAYOUTS, synced_preset_store_path=store)
    await fresh.state(ps=10).sync()

    c0 = fresh._ctrl["c0"]
    assert c0.active_layout == "whole"
    assert c0.active_layout_source == "preset"
    assert c0.applied_layout.layout == "whole"
    assert fresh.curr_layout == "whole"
    assert set(fresh.seg_idx) == {"posts", "eaves"}
    assert fresh.tag_idx["posts"] == {"posts"}
    assert fresh.device_state.applied(c0.device_identity).layout == "whole"
    reports = await fresh.layout_drift()
    assert all(r.layout_name == "whole" and r.source == "active" for r in reports.values())


async def test_loading_an_unsynced_preset_keeps_the_layout(fake_wled, tmp_path):
    install = await create_installation(
        TWO_LAYOUTS, layout="whole", synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.state(ps=1).sync()
    assert install._ctrl["c0"].active_layout_source == "set_layout"
    assert install.curr_layout == "whole"


async def test_loading_a_synced_preset_renamed_on_the_controller_warns(fake_wled, tmp_path):
    install = await create_installation(
        TWO_LAYOUTS, layout="whole", synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("glow", id=10)
    await install.set_layout("main").sync()
    install._ctrl["c0"].presets[10].n = "hand edited"
    with pytest.warns(RuntimeWarning, match="not adopting its recorded layout 'whole'"):
        await install.state(ps=10).sync()
    assert install._ctrl["c0"].active_layout == "main"
    assert install._ctrl["c1"].active_layout == "whole"
    assert install.curr_layout == "main"  # the controllers disagree


# --- sync_save_playlist() -----------------------------------------------------

async def _with_synced_looks(tmp_path, cfg=FAKE_INSTALL, layout="main"):
    """An installation with two synced looks saved at ids 10 and 11."""
    install = await create_installation(
        cfg, layout=layout, synced_preset_store_path=tmp_path / "synced.json"
    )
    await install.sync_save("warm", id=10, prepend_layout=False)
    await install.sync_save("cool", id=11, prepend_layout=False)
    return install


async def test_sync_save_playlist_saves_a_playlist_on_every_controller(fake_wled, tmp_path):
    install = await _with_synced_looks(tmp_path)
    await install.sync_save_playlist("alt", [10, 11], dur=600, transition=20, id=12)
    for name in ("c0", "c1"):
        dev = install._ctrl[name]
        assert dev.post_history[0]["o"] is True
        preset = dev.presets[12]
        assert preset.n == "alt"
        assert preset.is_playlist
        assert preset.playlist == {
            "ps": [10, 11], "dur": [600, 600], "transition": [20, 20], "repeat": 0, "end": 0,
        }
    recorded = install._synced_presets.devices_for(12)
    assert set(recorded) == {install.identity_by_ctrl[n].key for n in ("c0", "c1")}
    assert all("layout" not in r for r in recorded.values())


async def test_sync_save_playlist_takes_timings_per_preset(fake_wled, tmp_path):
    install = await _with_synced_looks(tmp_path)
    await install.sync_save_playlist(
        "alt", [10, 11, 10], dur=[600, 300, 0], transition=[20, 0, 5], repeat=2, end=11, id=12
    )
    assert install._ctrl["c0"].presets[12].playlist == {
        "ps": [10, 11, 10], "dur": [600, 300, 0], "transition": [20, 0, 5],
        "repeat": 2, "end": 11,
    }


async def test_sync_save_playlist_picks_an_id_outside_the_playlist(fake_wled, tmp_path):
    install = await create_installation(
        FAKE_INSTALL, synced_preset_store_path=tmp_path / "synced.json"
    )
    # Presets 1 and 2 exist on both controllers but aren't synced.
    with pytest.warns(RuntimeWarning, match="aren't recorded as synced"):
        await install.sync_save_playlist("alt", [1, 2], dur=50, id=(1, 5), overwrite=True)
    assert install._ctrl["c0"].presets[3].is_playlist


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"presets": []}, "needs at least one preset"),
        ({"presets": [10] * 101}, "at most 100"),
        ({"presets": [10, 251]}, "1-250"),
        ({"dur": [600]}, "dur has 1 values for 2 presets"),
        ({"transition": [-1, 0]}, "0 or more"),
        ({"repeat": -1}, "repeat must be"),
        ({"end": 251}, "end must be"),
        ({"id": 10}, "in the playlist itself"),
        ({"presets": [10, 99]}, r"\{99: \['c0', 'c1'\]\}"),
        ({"name": "x" * 33}, "32-byte"),
    ],
)
async def test_sync_save_playlist_rejects_bad_arguments(fake_wled, tmp_path, kwargs, match):
    install = await _with_synced_looks(tmp_path)
    args = {"name": "alt", "presets": [10, 11], "dur": 600, "id": 12} | kwargs
    with pytest.raises(ValueError, match=match):
        await install.sync_save_playlist(**args)


async def test_sync_save_playlist_pushes_a_staged_preset_load_first(fake_wled, tmp_path):
    install = await _with_synced_looks(tmp_path)
    dev = install._ctrl["c0"]
    install.state(ps=10)
    before = len(dev.post_history)
    await install.sync_save_playlist("alt", [10, 11], dur=600, id=12)
    assert len(dev.post_history) - before == 2
    assert dev.post_history[1].get("ps") == 10
    assert "ps" not in dev.post_history[0]


async def test_sync_save_playlist_warns_when_it_doesnt_land_as_a_playlist(
    fake_wled, monkeypatch, tmp_path
):
    install = await _with_synced_looks(tmp_path)
    dev = install._ctrl["c0"]
    real_update_presets = type(dev)._update_presets

    async def snapshot_instead(self):
        await real_update_presets(self)
        if 12 in self.presets:
            self.presets[12].playlist = None

    monkeypatch.setattr(type(dev), "_update_presets", snapshot_instead)
    monkeypatch.setattr("wled_conductor.device._PSAVE_TIMEOUT", 0.1)
    with pytest.warns(RuntimeWarning, match="didn't show up as a playlist named 'alt'"):
        await install.sync_save_playlist("alt", [10, 11], dur=600, id=12, ctrl_names=["c0"])


async def test_loading_a_playlist_preset_keeps_the_layout(fake_wled, tmp_path):
    install = await _with_synced_looks(tmp_path, cfg=TWO_LAYOUTS, layout="whole")
    await install.sync_save_playlist("alt", [10, 11], dur=600, id=12)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await install.state(ps=12).sync()
    assert install.curr_layout == "whole"


async def test_sync_save_refuses_a_staged_playlist(fake_wled, tmp_path):
    install = await _with_synced_looks(tmp_path)
    install.state(playlist={"ps": [10, 11], "dur": 600})
    with pytest.raises(ValueError, match="use sync_save_playlist"):
        await install.sync_save("alt", id=12, prepend_layout=False)


async def test_starting_a_playlist_rereads_state(fake_wled, monkeypatch, tmp_path):
    install = await _with_synced_looks(tmp_path)
    dev = install._ctrl["c0"]
    calls = []
    real_status_update = type(dev).status_update

    async def counting(self):
        calls.append(self.ctrl_name)
        return await real_status_update(self)

    monkeypatch.setattr(type(dev), "status_update", counting)
    await install.state(playlist={"ps": [10, 11], "dur": 600}).sync()
    assert sorted(calls) == ["c0", "c1"]
