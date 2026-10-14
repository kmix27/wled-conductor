import pytest

from wled_conductor.installation import Installation
from conftest import _assert_black_between_each_light, _seg_state_sans_i, _spy_on_illuminate

pytest.importorskip("ipywidgets")


FAKE_INSTALL = {
    "c0": {"ip": "10.0.0.20"},
}


async def test_boundary_slider_illuminates_initial_index(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    assert install.c0.state.seg[0].i == [0, [255, 255, 255]]


async def test_boundary_slider_illuminates_on_slider_change(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    bs.slider.value = 23
    await bs._last_task

    assert install.c0.state.seg[0].i == [23, [255, 255, 255]]


async def test_boundary_slider_mark_button_records_boundary(fake_wled, tmp_path):
    install = await Installation.create(
        FAKE_INSTALL, boundary_store_path=tmp_path / "boundaries.json"
    )
    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    bs.slider.value = 23
    await bs._last_task
    bs.label_box.value = "branch_fork"
    bs.mark_button.click()
    await bs._last_task

    assert await install.get_boundaries("c0") == {
        "branch_fork": {"local": 23, "global": 23}
    }


async def test_boundary_slider_mark_button_without_label_does_not_record(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    bs.mark_button.click()

    assert await install.get_boundaries("c0") == {}


async def test_boundary_slider_restore_returns_to_original_state(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    original = _seg_state_sans_i(install.c0.state.seg[0])

    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task
    bs.slider.value = 23
    await bs._last_task

    await bs.restore()

    # Restores whatever the segment actually looked like when the slider
    # was constructed, not hard-coded black.
    assert _seg_state_sans_i(install.c0.state.seg[0]) == original


async def test_boundary_slider_restore_button_triggers_restore(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    original = _seg_state_sans_i(install.c0.state.seg[0])

    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    bs.restore_button.click()
    await bs._last_task

    assert _seg_state_sans_i(install.c0.state.seg[0]) == original


async def test_boundary_slider_restores_a_running_effect_not_just_black(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    device = install.c0
    await device.set_effect(11, seg_id=0).set_speed(180, seg_id=0).update()
    original = _seg_state_sans_i(device.state.seg[0])

    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task
    bs.slider.value = 23
    await bs._last_task

    await bs.restore()

    assert _seg_state_sans_i(device.state.seg[0]) == original
    assert device.state.seg[0].fx == 11
    assert device.state.seg[0].sx == 180


async def test_boundary_slider_does_not_grow_device_state_history(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    device = install.c0
    history_before = len(device.state_history)

    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task
    bs.slider.value = 23
    await bs._last_task
    await bs.restore()

    # None of the slider's own illuminate/black/restore calls should have
    # landed on the undo stack.
    assert len(device.state_history) == history_before


async def test_boundary_slider_rejects_empty_range(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    with pytest.raises(ValueError):
        install.boundary_slider("c0", seg_id=0, start=10, stop=10)


async def test_boundary_slider_slider_bounds_match_range(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    bs = install.boundary_slider("c0", seg_id=0, start=5, stop=50)
    await bs._last_task

    assert bs.slider.min == 5
    assert bs.slider.max == 49


async def test_boundary_slider_blacks_out_previous_pixel_on_slider_change(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    calls = _spy_on_illuminate(install.c0)

    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    bs.slider.value = 23
    await bs._last_task
    bs.slider.value = 40
    await bs._last_task

    _assert_black_between_each_light(calls)
    assert [c[0] for c in calls[0::2]] == [0, 23, 40]
