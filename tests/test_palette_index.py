"""Coverage for palette_index.py's PaletteIndexStore -- previously zero
(this store is new, 2026-08-25). Mirrors test_boundary_finder.py's style
for the store-level tests; end-to-end fast/slow-path coverage through
Device lives in test_device.py instead (it needs the fake_wled fixture).
"""

import pytest

from wled_conductor.boundary_finder import DeviceIdentity
from wled_conductor.palette_index import PaletteIndexStore


IDENT = DeviceIdentity(mac="aabbcc112233", ip="10.0.0.5", name="t0")


def test_get_on_unindexed_identity_returns_none(tmp_path):
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    assert store.get(IDENT) is None


def test_is_stale_true_when_never_indexed(tmp_path):
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    assert store.is_stale(IDENT, live_static_count=72) is True


def test_set_index_then_get_round_trips_builtin_data(tmp_path):
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(
        IDENT,
        static_count=72,
        builtin_data={6: [[0, 255, 0, 0]], 71: [[0, 0, 0, 255]]},
        first_mutable_page=9,
        palcount=78,
        ver="16.0.1",
    )
    entry = store.get(IDENT)
    assert entry["static_count"] == 72
    assert entry["first_mutable_page"] == 9
    assert entry["palcount"] == 78
    assert entry["ver"] == "16.0.1"
    # Ids round-trip as real ints, not the JSON string keys they're
    # persisted under on disk.
    assert entry["builtin_data"] == {6: [[0, 255, 0, 0]], 71: [[0, 0, 0, 255]]}
    assert all(isinstance(k, int) for k in entry["builtin_data"])


def test_set_index_persists_to_disk_immediately(tmp_path):
    path = tmp_path / "palette_index.json"
    store = PaletteIndexStore(path)
    store.set_index(
        IDENT, static_count=72, builtin_data={6: [[0, 0, 0, 0]]},
        first_mutable_page=9, palcount=72,
    )
    reloaded = PaletteIndexStore(path)
    assert reloaded.get(IDENT)["builtin_data"] == {6: [[0, 0, 0, 0]]}


def test_is_stale_false_when_static_count_matches(tmp_path):
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(
        IDENT, static_count=72, builtin_data={}, first_mutable_page=9, palcount=72,
    )
    assert store.is_stale(IDENT, live_static_count=72) is False


def test_is_stale_true_when_static_count_changed(tmp_path):
    """The actual invalidation trigger: a firmware upgrade shifts the
    static block (e.g. 71 -> 72 built-ins, possibly also crossing the
    16.0.0 custom-id-base boundary -- see the design doc) -- the cached
    builtin_data/first_mutable_page can no longer be trusted."""
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(
        IDENT, static_count=71, builtin_data={}, first_mutable_page=9,
        palcount=71, ver="14.0.0",
    )
    assert store.is_stale(IDENT, live_static_count=72) is True


def test_set_bb_distance_requires_existing_index_entry(tmp_path):
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    with pytest.raises(KeyError):
        store.set_bb_distance(IDENT, {6: []}, top_n=10)


def test_set_bb_distance_round_trips(tmp_path):
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(
        IDENT, static_count=72, builtin_data={6: [[0, 0, 0, 0]]},
        first_mutable_page=9, palcount=72,
    )
    store.set_bb_distance(IDENT, {6: [{"id": 7, "d": 1.5}]}, top_n=10)
    entry = store.get(IDENT)
    assert entry["bb_distance"] == {6: [{"id": 7, "d": 1.5}]}
    assert all(isinstance(k, int) for k in entry["bb_distance"])
    assert entry["bb_top_n"] == 10


def test_set_bb_distance_only_ever_stores_what_it_was_given(tmp_path):
    """PaletteIndexStore itself doesn't trim -- trimming to top_n is the
    caller's (Device.build_distance_data()'s) job, proven in
    test_palette_index_device.py. This just confirms the store is a
    faithful passthrough plus a recorded top_n, nothing more -- so a
    caller that (correctly) hands it a pre-trimmed top-10 list gets
    exactly that back, not silently re-expanded or re-trimmed to some
    other size."""
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(
        IDENT, static_count=72, builtin_data={6: [[0, 0, 0, 0]], 7: [[0, 0, 0, 0]]},
        first_mutable_page=9, palcount=72,
    )
    three_entries = [{"id": 7, "d": 1.0}, {"id": 8, "d": 2.0}, {"id": 9, "d": 3.0}]
    store.set_bb_distance(IDENT, {6: three_entries}, top_n=3)
    entry = store.get(IDENT)
    assert entry["bb_distance"][6] == three_entries
    assert entry["bb_top_n"] == 3


def test_set_bb_distance_overwrites_top_n_and_entries_on_recache(tmp_path):
    """A later, larger-top_n set_bb_distance() call (Device.
    build_distance_data() re-caching after finding the old cache
    insufficient) replaces both the entries and the recorded top_n --
    wholesale replace, same convention as set_index()."""
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(
        IDENT, static_count=72, builtin_data={6: [[0, 0, 0, 0]]},
        first_mutable_page=9, palcount=72,
    )
    store.set_bb_distance(IDENT, {6: [{"id": 7, "d": 1.0}]}, top_n=1)
    store.set_bb_distance(
        IDENT, {6: [{"id": 7, "d": 1.0}, {"id": 8, "d": 2.0}]}, top_n=2
    )
    entry = store.get(IDENT)
    assert entry["bb_top_n"] == 2
    assert len(entry["bb_distance"][6]) == 2


def test_set_index_drops_previously_cached_bb_distance(tmp_path):
    """A fresh setup_palette_index() pass (set_index()) invalidates any
    bb_distance cached against the OLD builtin_data -- it must not survive
    a wholesale re-index, since it was computed against ids/data that may
    no longer be accurate."""
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(
        IDENT, static_count=72, builtin_data={6: [[0, 0, 0, 0]]},
        first_mutable_page=9, palcount=72,
    )
    store.set_bb_distance(IDENT, {6: [{"id": 7, "d": 1.5}]}, top_n=10)
    store.set_index(
        IDENT, static_count=72, builtin_data={6: [[1, 1, 1, 1]]},
        first_mutable_page=9, palcount=73,
    )
    entry = store.get(IDENT)
    assert "bb_distance" not in entry
    assert "bb_top_n" not in entry


def test_different_devices_do_not_collide(tmp_path):
    a = DeviceIdentity(mac="aaaaaaaaaaaa", ip="10.0.0.1")
    b = DeviceIdentity(mac="bbbbbbbbbbbb", ip="10.0.0.2")
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    store.set_index(a, static_count=72, builtin_data={6: [[1]]}, first_mutable_page=9, palcount=72)
    store.set_index(b, static_count=71, builtin_data={6: [[2]]}, first_mutable_page=8, palcount=71)
    assert store.get(a)["static_count"] == 72
    assert store.get(b)["static_count"] == 71
    assert store.is_stale(a, live_static_count=71) is True  # a's own cache is 72
    assert store.is_stale(b, live_static_count=71) is False
