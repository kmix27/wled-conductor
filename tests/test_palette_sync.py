import pytest

from wled_conductor.colors import Color
from wled_conductor.named_colors import Colors
from wled_conductor.palette_sync import (
    SyncedPaletteStore,
    _ensure_terminal_stop,
    build_custom_palette_stops,
)


# --- SyncedPaletteStore -------------------------------------------------------

def test_store_round_trips_to_disk(tmp_path):
    path = tmp_path / "synced.json"
    store = SyncedPaletteStore(path)
    assert store.all_slots() == []
    assert not store.is_synced(2)

    store.mark_synced(2, "dusk", ["mac:aaa", "mac:bbb"])
    assert store.is_synced(2)
    assert store.all_slots() == [2]
    assert store.devices_for(2).keys() == {"mac:aaa", "mac:bbb"}
    assert store.devices_for(2)["mac:aaa"]["name"] == "dusk"

    reloaded = SyncedPaletteStore(path)
    assert reloaded.is_synced(2)
    assert reloaded.devices_for(2)["mac:bbb"]["name"] == "dusk"


def test_mark_synced_keeps_other_devices_records(tmp_path):
    store = SyncedPaletteStore(tmp_path / "synced.json")
    store.mark_synced(5, "a", ["mac:aaa"])
    store.mark_synced(5, "b", ["mac:bbb"])
    assert store.devices_for(5)["mac:aaa"]["name"] == "a"
    assert store.devices_for(5)["mac:bbb"]["name"] == "b"


def test_names_for_lists_one_devices_palettes_by_slot(tmp_path):
    store = SyncedPaletteStore(tmp_path / "synced.json")
    store.mark_synced(0, "dusk", ["mac:aaa", "mac:bbb"])
    store.mark_synced(3, "", ["mac:aaa"])
    assert store.names_for("mac:aaa") == {0: "dusk", 3: ""}
    assert store.names_for("mac:bbb") == {0: "dusk"}
    assert store.names_for("mac:ccc") == {}


def test_forget_drops_only_the_given_devices(tmp_path):
    store = SyncedPaletteStore(tmp_path / "synced.json")
    store.mark_synced(1, "a", ["mac:aaa", "mac:bbb"])
    store.forget(1, ["mac:aaa"])
    assert store.devices_for(1).keys() == {"mac:bbb"}
    store.forget(1, ["mac:bbb"])
    assert store.all_slots() == []


def test_clear_forgets_only_given_slots(tmp_path):
    store = SyncedPaletteStore(tmp_path / "synced.json")
    store.mark_synced(1, "a", ["mac:aaa"])
    store.mark_synced(2, "b", ["mac:aaa"])
    store.clear([1])
    assert not store.is_synced(1)
    assert store.is_synced(2)


def test_writes_keep_another_stores_writes(tmp_path):
    path = tmp_path / "synced.json"
    one, two = SyncedPaletteStore(path), SyncedPaletteStore(path)
    one.mark_synced(1, "a", ["mac:aaa"])
    two.mark_synced(2, "b", ["mac:bbb"])
    two.forget(3, ["mac:bbb"])
    two.clear([4])
    assert SyncedPaletteStore(path).all_slots() == [1, 2]


# --- _ensure_terminal_stop -----------------------------------------------------

def test_ensure_terminal_stop_appends_when_missing():
    raw = [[0, 1, 2, 3], [128, 4, 5, 6]]
    out = _ensure_terminal_stop(raw)
    assert out == [[0, 1, 2, 3], [128, 4, 5, 6], [255, 4, 5, 6]]


def test_ensure_terminal_stop_is_idempotent_when_present():
    raw = [[0, 1, 2, 3], [255, 9, 9, 9]]
    assert _ensure_terminal_stop(raw) == raw


def test_ensure_terminal_stop_rejects_empty():
    with pytest.raises(ValueError, match="empty"):
        _ensure_terminal_stop([])


# --- build_custom_palette_stops ------------------------------------------------

def test_build_stops_sorts_and_appends_terminator():
    stops = [(128, Colors.RED), (0, Colors.BLACK)]
    raw = build_custom_palette_stops(stops)
    assert raw == [
        [0, 0, 0, 0],
        [128, *Colors.RED.value.tuple],
        [255, *Colors.RED.value.tuple],
    ]


def test_build_stops_accepts_plain_color_and_no_terminator_needed():
    stops = [(0, Color(1, 2, 3)), (255, Color(9, 8, 7))]
    raw = build_custom_palette_stops(stops)
    assert raw == [[0, 1, 2, 3], [255, 9, 8, 7]]


def test_build_stops_keeps_input_order_for_tied_positions():
    stops = [(128, Colors.RED), (128, Colors.GREEN), (255, Colors.BLACK)]
    raw = build_custom_palette_stops(stops)
    assert raw[0] == [128, *Colors.RED.value.tuple]
    assert raw[1] == [128, *Colors.GREEN.value.tuple]


def test_build_stops_rejects_empty():
    with pytest.raises(ValueError, match="at least one"):
        build_custom_palette_stops([])


def test_build_stops_rejects_out_of_range_position():
    with pytest.raises(ValueError, match="0-255"):
        build_custom_palette_stops([(300, Colors.RED)])


def test_build_stops_rejects_too_many_stops_needing_terminator():
    # 18 explicit stops, none at 255 -- needs a 19th (terminator), over the cap.
    stops = [(i, Colors.RED) for i in range(0, 180, 10)]
    assert len(stops) == 18
    with pytest.raises(ValueError, match="18"):
        build_custom_palette_stops(stops)


def test_build_stops_allows_18_explicit_when_last_is_already_255():
    stops = [(i, Colors.RED) for i in range(0, 255, 15)] + [(255, Colors.RED)]
    assert len(stops) == 18
    raw = build_custom_palette_stops(stops)
    assert len(raw) == 18
    assert raw[-1][0] == 255
