import warnings

import pytest

from wled_conductor.colors import Color
from wled_conductor.models import Segment, State
from wled_conductor.named_colors import Colors


def test_segment_construction_normalizes_col_slots():
    seg = Segment(id=0, col=[Colors.RED, Color(0, 255, 0), "#0000ff"])
    assert seg.col == [[255, 0, 0], [0, 255, 0], [0, 0, 255]]


def test_segment_construction_wraps_a_bare_colors_member():
    seg = Segment(id=0, col=Colors.RED)
    assert seg.col == [[255, 0, 0]]


def test_segment_update_normalizes_col_slots():
    seg = Segment(id=0)
    seg.update({"col": [Colors.RED, Colors.BLACK]})
    assert seg.col == [[255, 0, 0], [0, 0, 0]]
    assert seg.tocommand()["col"] == [[255, 0, 0], [0, 0, 0]]


def test_segment_tocommand_only_includes_changed_fields():
    seg = Segment(id=0, start=0, stop=130, len=130, bri=255)
    assert seg.tocommand() == {}
    seg.update({"bri": 100})
    assert seg.tocommand() == {"id": 0, "bri": 100}


def test_segment_update_always_carries_id():
    seg = Segment(id=3)
    seg.update({"rev": True})
    cmd = seg.tocommand()
    assert cmd["id"] == 3
    assert cmd["rev"] is True


def test_state_todict_filters_by_key_not_value():
    # Regression test for the notebook bug: the filter compared *values*
    # against the string "seg" instead of filtering the "seg" *key* out of
    # the generic dict before re-adding the properly-resolved segment list.
    state = State(on=True, bri=128, seg=[{"id": 0, "bri": 200}])
    d = state.todict()
    assert d["seg"] == [{"id": 0, "bri": 200}]
    assert d["on"] is True
    assert d["bri"] == 128


def test_state_tocommand_empty_when_untouched():
    state = State(on=True, bri=128, seg=[{"id": 0, "bri": 200}])
    assert state.tocommand() == {}


def test_state_seg_id_update_uses_segment_id_not_list_position():
    # Build segments whose ids intentionally don't match their list position,
    # which the old `self.seg[s]` indexing would have gotten wrong.
    state = State(seg=[{"id": 5}, {"id": 2}])
    state.seg_id_update(2, {"bri": 42})
    cmd = state.tocommand()
    (seg_cmd,) = cmd["seg"]
    assert seg_cmd["id"] == 2
    assert seg_cmd["bri"] == 42


def test_state_seg_id_update_rejects_unknown_id():
    state = State(seg=[{"id": 0}])
    try:
        state.seg_id_update(99, {"bri": 1})
    except ValueError as e:
        assert "99" in str(e)
    else:
        raise AssertionError("expected ValueError for unknown seg_id")


def test_state_recognizes_bs_blending_style_field():
    # Regression test for the crash reported after upgrading to WLED 0.16.1:
    # `TypeError: State.__init__() got an unexpected keyword argument 'bs'`.
    # "bs" (blending style) is now a modeled field, not an unknown one.
    state = State.from_json({"on": True, "bri": 100, "bs": 3, "seg": []})
    assert state.bs == 3
    assert state._unknown == {}


def test_state_from_json_tolerates_unmodeled_future_fields():
    # Forward-compat regression test: a field WLED adds that this package
    # hasn't been taught about yet should degrade to a warning, not a crash.
    with pytest.warns(UserWarning, match="totally_new_future_field"):
        state = State.from_json(
            {"on": True, "bri": 100, "totally_new_future_field": 42, "seg": []}
        )
    assert not hasattr(state, "totally_new_future_field")
    assert state._unknown == {"totally_new_future_field": 42}
    assert state.on is True
    assert state.bri == 100


def test_segment_from_json_tolerates_unmodeled_future_fields():
    with pytest.warns(UserWarning, match="totally_new_seg_field"):
        seg = Segment.from_json({"id": 0, "bri": 50, "totally_new_seg_field": "x"})
    assert seg.id == 0
    assert seg.bri == 50
    assert seg._unknown == {"totally_new_seg_field": "x"}


def test_segment_recognizes_bm_and_lc_fields():
    # bm (blend mode) and lc (light capabilities bitmask) were added to
    # Segment 2026-08-14 -- regression coverage so they don't regress back
    # to unknown-field warnings.
    seg = Segment.from_json({"id": 0, "bm": 2, "lc": 5})
    assert seg.bm == 2
    assert seg.lc == 5
    assert seg._unknown == {}


def test_state_recognizes_multirelay_field():
    # MultiRelay usermod state block, added 2026-08-14.
    state = State.from_json({"on": True, "MultiRelay": {"relay": 0, "on": True}})
    assert state.MultiRelay == {"relay": 0, "on": True}
    assert state._unknown == {}


def test_state_from_json_with_unknown_fields_still_parses_nested_segments():
    # The unknown-field tolerance needs to survive nested segment parsing too.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        state = State.from_json(
            {
                "on": True,
                "bs": 1,
                "seg": [{"id": 0, "bri": 10, "future_seg_field": True}],
            }
        )
    assert state.seg[0].id == 0
    assert state.seg[0].bri == 10
    assert state.seg[0]._unknown == {"future_seg_field": True}


def test_presets_from_json_parses_state_presets():
    # Roadmap item 1 follow-up (2026-08-14 unification-scope section):
    # /presets.json entries are a flat merge of preset-only metadata (n, ql)
    # with the same fields a live State has -- State.from_json() should work
    # directly on each entry without a separate parsing path.
    raw = {
        "1": {
            "n": "Warm White",
            "ql": "WW",
            "on": True,
            "bri": 200,
            "seg": [{"id": 0, "bri": 200}],
        },
        "2": {"n": "Party", "on": True, "bri": 255},
    }
    parsed = State.presets_from_json(raw)
    assert set(parsed.keys()) == {1, 2}
    assert parsed[1].n == "Warm White"
    assert parsed[1].ql == "WW"
    assert parsed[1].bri == 200
    assert parsed[1].seg[0].bri == 200
    assert parsed[1].is_playlist is False


def test_presets_from_json_skips_reserved_and_empty_slots():
    # WLED reserves preset id 0 and /presets.json can carry empty/placeholder
    # entries for unused slots -- these aren't real presets and shouldn't be
    # parsed into State objects.
    raw = {"0": {}, "1": {"n": "Warm White", "on": True}}
    parsed = State.presets_from_json(raw)
    assert set(parsed.keys()) == {1}


def test_presets_from_json_handles_playlist_shaped_entries():
    # WLED can save a playlist under a preset id instead of a state snapshot
    # -- playlist-shaped entries have a "playlist" key and no "seg". State
    # already models "playlist", so parsing still succeeds; is_playlist lets
    # calling code tell the two shapes apart.
    raw = {
        "5": {
            "n": "Evening Cycle",
            "playlist": {
                "ps": [1, 2, 3],
                "dur": [100, 100, 100],
                "transition": [7, 7, 7],
                "repeat": 0,
                "end": 0,
            },
        },
    }
    parsed = State.presets_from_json(raw)
    assert parsed[5].is_playlist is True
    assert parsed[5].seg is None


def test_state_ql_field_modeled_not_unknown():
    # ql (quick-load label) only shows up in /presets.json entries -- now a
    # real field instead of falling into ._unknown on every preset load.
    state = State.from_json({"n": "Warm White", "ql": "WW", "on": True})
    assert state.ql == "WW"
    assert state._unknown == {}


def test_segment_is_padding_identifies_wled_placeholder_slots():
    # Confirmed by reading WLED's json.cpp: presets saved with segment
    # bounds on pad "seg" out to the controller's max segment count with
    # `seg0["stop"] = 0;` and nothing else set. That exact shape -- stop==0,
    # every other field None -- is how a padding slot is told apart from a
    # real (if degenerate) segment.
    padding = Segment.from_json({"stop": 0})
    assert padding.is_padding is True

    real_but_stopped = Segment.from_json({"id": 3, "start": 10, "stop": 0})
    assert real_but_stopped.is_padding is False


def test_presets_from_json_strips_segment_bounds_padding():
    # Real-world shape the user found: a preset saved with segment bounds on
    # (the psave default) contains all 8 real segments PLUS padding entries
    # out to MAX_NUM_SEGMENTS (32 on this fleet's ESP32 boards without
    # PSRAM). Padding entries all carry id=None, so if they weren't
    # stripped they'd collide in State._seg_map (last one wins, silently).
    real_segs = [{"id": i, "start": i * 130, "stop": (i + 1) * 130} for i in range(8)]
    padding_segs = [{"stop": 0} for _ in range(24)]
    raw = {
        "1": {
            "n": "Warm White",
            "on": True,
            "bri": 200,
            "seg": real_segs + padding_segs,
        }
    }
    parsed = State.presets_from_json(raw)
    assert len(parsed[1].seg) == 8
    assert [s.id for s in parsed[1].seg] == list(range(8))
    assert all(not s.is_padding for s in parsed[1].seg)
    assert set(parsed[1]._seg_map.keys()) == set(range(8))
