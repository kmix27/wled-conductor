"""Installation.select(): previewing which segments a selector matches."""

import pytest

from wled_conductor.installation import Installation
from wled_conductor.models import Segment
from wled_conductor.tag_query import TagQuerySyntaxError

INSTALL = {
    "c0": {
        "ip": "10.0.5.10",
        "named_segments": {
            "main": [
                ("post_left", Segment(id=0, start=0, stop=50), {"post", "left"}),
                ("eave_north", Segment(id=1, start=50, stop=100), {"eave", "north"}),
                ("eave_north_overlay", Segment(id=2, start=50, stop=100), {"eave", "overlay"}),
            ],
        },
    },
    "c1": {
        "ip": "10.0.5.11",
        "named_segments": {
            "main": [
                ("eave_south", Segment(id=0, start=0, stop=80), {"eave", "south"}),
                ("ridge_top", Segment(id=1, start=80, stop=150), {"ridge"}),
                ("post_right", Segment(id=2, start=150, stop=200), {"post", "right"}),
            ],
        },
    },
}


async def _install():
    inst = await Installation.create(INSTALL)
    await inst.set_layout("main").sync()
    return inst


def _queued(inst):
    """The names `seg()` queued an update on, in controller and id order."""
    out = []
    for device in inst.ctrl:
        by_id = {sid: name for name, sid in device.named_seg_index.items()}
        ids = sorted(s["id"] for s in device.state.tocommand().get("seg", []))
        out.extend(by_id[i] for i in ids)
    return out


SELECTORS = [
    ({}, ["post_left", "eave_north", "eave_north_overlay", "eave_south", "ridge_top", "post_right"]),
    ({"seg_kwd": "eave"}, ["eave_north", "eave_north_overlay", "eave_south"]),
    ({"seg_kwd": ["post", "ridge"]}, ["post_left", "ridge_top", "post_right"]),
    ({"seg_tags": ["north", "south"]}, ["eave_north", "eave_south"]),
    ({"seg_tags": ["eave", "north"], "tag_mode": "all"}, ["eave_north"]),
    ({"where_tags": "post | (eave & !overlay)"}, ["post_left", "eave_north", "eave_south", "post_right"]),
    ({"exclude_kwd": "eave"}, ["post_left", "ridge_top", "post_right"]),
    ({"seg_kwd": "eave", "exclude_kwd": "overlay"}, ["eave_north", "eave_south"]),
    ({"seg_kwd": "eave", "seg_tags": ["overlay"]}, ["eave_north_overlay"]),
    ({"seg_kwd": "post", "where_tags": "right"}, ["post_right"]),
    ({"seg_id": 1}, ["eave_north", "ridge_top"]),
    ({"seg_id": [0, 2]}, ["post_left", "eave_north_overlay", "eave_south", "post_right"]),
    ({"seg_id": "even"}, ["post_left", "eave_north_overlay", "eave_south", "post_right"]),
    ({"seg_id": "odd"}, ["eave_north", "ridge_top"]),
    # A name or tag selector wins over `seg_id`, as in `seg()`.
    ({"seg_kwd": "ridge", "seg_id": 0}, ["ridge_top"]),
    ({"seg_kwd": "nothing_matches"}, []),
    ({"where_tags": "post & eave"}, []),
]


@pytest.mark.parametrize("selector, expected", SELECTORS)
async def test_select_matches_in_controller_and_id_order(fake_wled, selector, expected):
    inst = await _install()
    assert inst.select(**selector) == expected


@pytest.mark.parametrize("selector, expected", SELECTORS)
async def test_select_agrees_with_what_seg_queues(fake_wled, selector, expected):
    inst = await _install()
    preview = inst.select(**selector)
    inst.seg(**selector, bri=77)
    assert _queued(inst) == preview


async def test_select_changes_nothing(fake_wled):
    inst = await _install()
    inst.select(seg_kwd="eave")
    assert all(d.state.tocommand() == {} for d in inst.ctrl)


async def test_select_names_an_unnamed_segment_by_controller_and_id(fake_wled):
    inst = await Installation.create(INSTALL)  # no layout applied: no names
    assert inst.select(seg_id=0) == ["c0[0]", "c1[0]"]


async def test_select_raises_as_seg_does(fake_wled):
    inst = await _install()
    with pytest.raises(ValueError, match="tag_mode"):
        inst.select(seg_tags=["post"], tag_mode="most")
    with pytest.raises(TagQuerySyntaxError):
        inst.select(where_tags="post &")
    # A name on only one controller isn't a `seg_id` for the others.
    with pytest.raises(KeyError):
        inst.select(seg_id="post_left")
    with pytest.raises(KeyError):
        inst.seg(seg_id="post_left", bri=1)


async def test_select_raises_on_a_missing_id(fake_wled):
    inst = await _install()
    with pytest.raises(ValueError, match="7"):
        inst.select(seg_id=7)


async def test_seg_raises_on_a_missing_id_before_anything_is_queued(fake_wled):
    inst = await _install()
    with pytest.raises(ValueError, match="7"):
        inst.seg(seg_id=[0, 7], bri=1)
    # The failed call left nothing behind for the next push to carry.
    inst.seg(seg_id=1, bri=200)
    assert [s["id"] for s in inst.c0.state.tocommand()["seg"]] == [1]
