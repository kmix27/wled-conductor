"""Partitioning a bus into named regions from its recorded boundaries.

A `<stem>_start` pixel belongs to the region after it and a `<stem>_end`
pixel to the region before it, so regions never overlap and a marker
names only the region it belongs to. The partition feeds the `boundary`
and overlay layouts and `runs()`, so the last tests check both.
"""

import warnings
from types import SimpleNamespace

import pytest

from conftest import make_json_blob
from wled_conductor.installation import Installation


def part(n, marks, *, sentinels=True):
    """Partition an `n`-LED bus marked `{label: local_index}`.

    Returns the regions and the warning messages raised. With
    `sentinels`, `bus_start`/`bus_end` are recorded too, as
    `mark_bus_bounds()` records them.
    """
    boundaries = {label: {"local": i} for label, i in marks.items()}
    if sentinels:
        boundaries = {"bus_start": {"local": 0}, "bus_end": {"local": n - 1}, **boundaries}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        regions = Installation._partition_bus_into_regions(
            None, SimpleNamespace(len=n), boundaries, "bus_start", "bus_end"
        )
    return regions, [str(w.message) for w in caught]


def assert_partition(regions, n):
    """Every LED of the bus is in exactly one region, in order."""
    covered = [i for _, lo, hi in regions for i in range(lo, hi + 1)]
    assert covered == list(range(n))


@pytest.mark.parametrize(
    "n, marks, expected",
    [
        # A lone `_end`: the LEDs after it are no one's.
        (100, {"trunk_end": 49}, [("trunk", 0, 49), ("unnamed", 50, 99)]),
        # A lone `_start`: the LEDs before it are no one's.
        (100, {"branch_start": 50}, [("unnamed", 0, 49), ("branch", 50, 99)]),
        # `_end`/`_end`: each end closes its own region.
        (30, {"a_end": 10, "b_end": 20}, [("a", 0, 10), ("b", 11, 20), ("unnamed", 21, 29)]),
        # `_start`/`_start`: each start opens its own region.
        (30, {"a_start": 10, "b_start": 20}, [("unnamed", 0, 9), ("a", 10, 19), ("b", 20, 29)]),
        # Cleanly paired markers, as the real installations record them.
        (
            130,
            {"trunk_end": 39, "mid_branch_start": 40, "mid_branch_end": 79, "upper_branch_start": 80},
            [("trunk", 0, 39), ("mid_branch", 40, 79), ("upper_branch", 80, 129)],
        ),
        # A pair with nothing between: the region is just its own markers.
        (30, {"a_start": 10, "a_end": 20}, [("unnamed", 0, 9), ("a", 10, 20), ("unnamed_2", 21, 29)]),
    ],
)
def test_marker_belongs_to_its_own_side(n, marks, expected):
    regions, _ = part(n, marks)
    assert regions == expected
    assert_partition(regions, n)


@pytest.mark.parametrize(
    "marks, expected",
    [
        # `_end` then `_start`: one seam, no region between.
        ({"a_end": 9, "b_start": 10}, [("a", 0, 9), ("b", 10, 29)]),
        # `_start`/`_start` 1 apart: a 1-LED region, not a seam.
        ({"a_start": 10, "b_start": 11}, [("unnamed", 0, 9), ("a", 10, 10), ("b", 11, 29)]),
        # `_end`/`_end` 1 apart: also a 1-LED region.
        ({"a_end": 10, "b_end": 11}, [("a", 0, 10), ("b", 11, 11), ("unnamed", 12, 29)]),
        # `_start` and `_end` on one pixel: a 1-LED region.
        ({"a_start": 10, "a_end": 10}, [("unnamed", 0, 9), ("a", 10, 10), ("unnamed_2", 11, 29)]),
    ],
)
def test_seams_one_apart(marks, expected):
    regions, _ = part(30, marks)
    assert regions == expected
    assert_partition(regions, 30)


@pytest.mark.parametrize(
    "marks, expected",
    [
        ({"a_start": 0}, [("a", 0, 29)]),
        ({"a_end": 29}, [("a", 0, 29)]),
        ({"a_start": 0, "a_end": 29}, [("a", 0, 29)]),
        # An `_end` on the first pixel and a `_start` on the last each
        # make a 1-LED region at the bus's edge.
        ({"a_end": 0}, [("a", 0, 0), ("unnamed", 1, 29)]),
        ({"b_start": 29}, [("unnamed", 0, 28), ("b", 29, 29)]),
        ({"a_end": 0, "b_start": 29}, [("a", 0, 0), ("unnamed", 1, 28), ("b", 29, 29)]),
    ],
)
def test_markers_on_the_bus_edges(marks, expected):
    for sentinels in (True, False):
        regions, _ = part(30, marks, sentinels=sentinels)
        assert regions == expected
        assert_partition(regions, 30)


def test_unmarked_bus_is_one_unnamed_region_without_a_warning():
    for sentinels in (True, False):
        regions, msgs = part(50, {}, sentinels=sentinels)
        assert regions == [("unnamed", 0, 49)]
        assert msgs == []


def test_cleanly_paired_markers_warn_nothing():
    _, msgs = part(130, {"trunk_end": 39, "branch_start": 40})
    assert msgs == []


def test_region_no_marker_names_warns():
    regions, msgs = part(100, {"trunk_end": 49})
    assert regions[1] == ("unnamed", 50, 99)
    assert len(msgs) == 1
    assert "50-99" in msgs[0] and "trunk_end@49" in msgs[0]


def test_region_between_two_unrelated_stems_is_ambiguous():
    regions, msgs = part(50, {"foo_start": 10, "bar_end": 20})
    assert ("foo_to_bar", 10, 20) in regions
    assert any("ambiguous" in m.lower() for m in msgs)


def test_repeated_name_on_one_bus_is_suffixed():
    regions, _ = part(100, {"a_end": 10, "a_start": 50})
    assert regions == [("a", 0, 10), ("unnamed", 11, 49), ("a_2", 50, 99)]


def test_non_conforming_label_is_skipped_with_a_warning():
    regions, msgs = part(50, {"knot_hole": 25})
    assert regions == [("unnamed", 0, 49)]
    assert any("knot_hole" in m for m in msgs)


# --- through the consumers ----------------------------------------------------


async def _lone_end(fake_wled, tmp_path):
    """One 100-LED bus with only `trunk_end@49` marked."""
    ip = "10.0.7.1"
    fake_wled._blobs[ip] = make_json_blob(
        ip, n_seg=1, seg_len=100, buses=[{"pin": [4], "start": 0, "len": 100}]
    )
    inst = await Installation.create(
        {"t0": {"ip": ip}}, boundary_store_path=tmp_path / "boundaries.json"
    )
    await inst.mark_bus_bounds("t0")
    await inst.mark_boundary("t0", "trunk_end", 49)
    return inst


async def test_generate_layouts_gives_a_lone_end_one_segment(fake_wled, tmp_path):
    inst = await _lone_end(fake_wled, tmp_path)
    with pytest.warns(RuntimeWarning, match="unnamed"):
        await inst.generate_layouts("t0", overlay_bm=1, patterns=["boundary", "boundary_overlay"])
    layouts = inst.cfg.controllers["t0"].layouts
    assert [(e.name, e.segment.start, e.segment.stop) for e in layouts["boundary"]] == [
        ("t0_s0_trunk", 0, 50),
        ("t0_s0_unnamed", 50, 100),
    ]
    assert [(e.name, e.segment.start, e.segment.stop) for e in layouts["boundary_overlay"]] == [
        ("t0_s0_trunk", 0, 50),
        ("t0_s0_trunk_overlay", 0, 50),
        ("t0_s0_unnamed", 50, 100),
        ("t0_s0_unnamed_overlay", 50, 100),
    ]


async def test_runs_give_a_lone_end_one_run(fake_wled, tmp_path):
    inst = await _lone_end(fake_wled, tmp_path)
    with pytest.warns(RuntimeWarning, match="unnamed"):
        runs = await inst.runs("t0")
    assert [(r.id, r.start, r.stop) for r in runs] == [
        ("t0.pin4.trunk", 0, 50),
        ("t0.pin4.unnamed", 50, 100),
    ]
