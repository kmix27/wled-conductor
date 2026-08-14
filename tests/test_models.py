import warnings

import pytest

from wled_control.models import Segment, State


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