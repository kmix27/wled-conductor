import pytest

from wled_control.installation import Installation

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

    assert install.get_boundaries("c0") == {"branch_fork": 23}


async def test_boundary_slider_mark_button_without_label_does_not_record(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    bs.mark_button.click()

    assert install.get_boundaries("c0") == {}


async def test_boundary_slider_clear_sets_segment_to_black(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    await bs.clear()

    assert install.c0.state.seg[0].col == [[0, 0, 0], [0, 0, 0], [0, 0, 0]]


async def test_boundary_slider_clear_button_triggers_clear(fake_wled):
    install = await Installation.create(FAKE_INSTALL)
    bs = install.boundary_slider("c0", seg_id=0, start=0, stop=50)
    await bs._last_task

    bs.clear_button.click()
    await bs._last_task

    assert install.c0.state.seg[0].col == [[0, 0, 0], [0, 0, 0], [0, 0, 0]]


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
