"""Coverage for models.py's Palette/StateDefinedPalette/DevicePalettes --
previously zero. See the 2026-08-25 code-review journal fragment for the
full bug list this covers: DevicePalettes crashing on a device with no
custom palettes, a bare `except:` silently colliding every usermod
palette onto one shared attribute name, `_parsed_data` reparsing on every
access, and build_distance_data() computing (and storing) the full
pairwise matrix instead of each palette's nearest neighbors.
"""

import warnings

import pytest

from wled_conductor.models import (
    DevicePalettes,
    Palette,
    StateDefinedPalette,
    _classify_mutable_palette_ids,
    _is_v16_plus,
    _parse_wled_version,
)


CUSTOM_A = [[0, 255, 0, 0], [128, 0, 255, 0], [255, 0, 0, 255]]  # id 200
CUSTOM_B = [[0, 0, 255, 0], [255, 255, 0, 0]]  # id 199


# ---------------------------------------------------------------------------
# Palette.create() factory / StateDefinedPalette split
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("id", [0, 1, 5])
def test_create_returns_state_defined_palette_for_ids_0_to_5(id):
    p = Palette.create(id, "Default")
    assert isinstance(p, StateDefinedPalette)
    assert p.ptype == "state_defined"


@pytest.mark.parametrize(
    "id,expected_ptype",
    [(6, "builtin"), (71, "builtin"), (72, "custom"), (200, "custom"), (201, "usermod"), (255, "usermod")],
)
def test_create_classifies_gradient_ids_by_ptype(id, expected_ptype):
    p = Palette.create(id, "", CUSTOM_A)
    assert isinstance(p, Palette)
    assert p.ptype == expected_ptype


def test_state_defined_palette_has_no_gradient_api():
    """The whole point of splitting this into its own type: no guard
    needed anywhere, calling a gradient-only accessor is a plain,
    immediate AttributeError."""
    p = Palette.create(0, "Default")
    assert not hasattr(p, "cstart")
    assert not hasattr(p, "distance")
    assert not hasattr(p, "to_lab")


def test_state_defined_palette_name_fallback():
    assert Palette.create(2, "").name == "state_defined_2"
    assert Palette.create(2, "* Color 1").name == "*_color_1"


# ---------------------------------------------------------------------------
# Palette naming
# ---------------------------------------------------------------------------


def test_palette_name_uses_real_name_when_present():
    p = Palette(10, "Fire", CUSTOM_A)
    assert p.name == "fire"


def test_palette_name_custom_fallback_is_id_derived():
    p = Palette(200, "", CUSTOM_A)
    assert p.name == "custom_0"
    p2 = Palette(198, "", CUSTOM_A)
    assert p2.name == "custom_2"


def test_palette_name_usermod_fallback_is_id_derived():
    """Regression: usermod ids (>=201) used to fall through to the same
    unconditional `''` name as a missing custom name, with no fallback --
    every usermod palette ended up named '' and collided in
    DevicePalettes. Now parallels the custom_<n> convention."""
    p = Palette(201, "", CUSTOM_A)
    assert p.name == "usermod_201"
    p2 = Palette(255, "", CUSTOM_A)
    assert p2.name == "usermod_255"


# ---------------------------------------------------------------------------
# Palette gradient data / caching
# ---------------------------------------------------------------------------


def test_palette_mutable_default_not_shared_across_instances():
    """Regression: `data: dict[int, list] = {}` was a mutable default
    argument -- harmless only by accident (nothing ever mutated it in
    place). Confirm two no-data Palettes don't share state."""
    a = Palette(72)
    b = Palette(73)
    assert a._raw is not b._raw
    assert a._colors is not b._colors
    assert a.n_colors == 0


def test_palette_colors_parsed_once():
    """Regression: cstart/cend used to re-derive from a `_parsed_data`
    property that rebuilt a fresh list of PaletteColor objects on every
    access. Same object back every time now confirms it's parsed once,
    not on every property access."""
    p = Palette(200, "", CUSTOM_A)
    assert p.cstart is p.cstart
    assert p.cend is p.cend
    assert p.cstart is p._colors[0]
    assert p.cend is p._colors[-1]


def test_palette_cN_attributes_set():
    p = Palette(200, "", CUSTOM_A)
    assert p.c0 is p._colors[0]
    assert p.c1 is p._colors[1]
    assert p.c2 is p._colors[2]


def test_palette_lab_colors_and_mean_lum():
    p = Palette(200, "", CUSTOM_A)
    labs = p.lab_colors()
    assert len(labs) == len(CUSTOM_A)
    assert p.mean_lab_lum() == pytest.approx(sum(l[0] for l in labs) / len(labs))


def test_palette_repr_has_no_typo():
    p = Palette(200, "Fire", CUSTOM_A)
    assert "Fire".lower() in repr(p) or "fire" in repr(p)
    assert "Pallet" not in repr(p)


# ---------------------------------------------------------------------------
# Palette.distance()
# ---------------------------------------------------------------------------


def test_distance_is_symmetric_across_orientations():
    """a.distance(b)'s 4 values are the same 4 numbers as b.distance(a)'s,
    just paired with orientation labels read the other way -- see
    distance()'s docstring. The *values* being interchangeable is exactly
    why the *labels* aren't: build_distance_data() calls both directions
    on purpose (see the regression test below)."""
    a = Palette(200, "a", CUSTOM_A)
    b = Palette(199, "b", CUSTOM_B)
    d_ab = {v["d"] for v in a.distance(b).values()}
    d_ba = {v["d"] for v in b.distance(a).values()}
    assert sorted(d_ab) == pytest.approx(sorted(d_ba))


def test_distance_zero_between_identical_gradients():
    # Same stops both ends -> a_start==b_start and a_end==b_end, so the
    # *best* orientation (rev_a or rev_b, not necessarily "default", which
    # compares a's end against b's start -- different ends of the same
    # gradient unless it's a flat single color) is ~0.
    a = Palette(200, "a", CUSTOM_A)
    b = Palette(199, "a-copy", CUSTOM_A)
    best = min(a.distance(b).values(), key=lambda o: o["d"])
    assert best["d"] == pytest.approx(0.0, abs=1e-6)


# ---------------------------------------------------------------------------
# DevicePalettes
# ---------------------------------------------------------------------------


def test_device_palettes_empty_data_does_not_crash():
    """Regression: DevicePalettes({}, {}) used to raise AttributeError on
    `delattr(self, '_tmp_pal')` -- a real case (a controller with zero
    custom/usermod palettes uploaded)."""
    dp = DevicePalettes([], {})
    assert dp._pal == {}
    assert dp.state_defined == {}
    assert dp.distance_data == {}


def test_device_palettes_splits_state_defined_from_gradient():
    data = {0: [], 200: CUSTOM_A}
    dp = DevicePalettes(["Default"], data)
    assert 0 in dp.state_defined
    assert isinstance(dp.state_defined[0], StateDefinedPalette)
    assert 0 not in dp._pal
    assert 200 in dp._pal


def test_device_palettes_name_lookup_out_of_range_id_does_not_crash():
    """Regression: a bare `except:` swallowed the IndexError from an
    out-of-range id lookup -- correct end behavior, but was silently
    catching everything, not just the expected IndexError."""
    dp = DevicePalettes(["Default"], {200: CUSTOM_A, 201: CUSTOM_B})
    assert dp._pal[200].name == "custom_0"
    assert dp._pal[201].name == "usermod_201"


def test_device_palettes_multiple_usermod_palettes_dont_collide():
    """Regression: every usermod palette used to resolve to the same ''
    name (see the usermod-fallback test above) and clobber each other via
    setattr -- only the last one survived attribute lookup even though
    all were still in `_pal`. Confirm both are independently reachable
    now."""
    dp = DevicePalettes([], {201: CUSTOM_A, 202: CUSTOM_B})
    assert dp.usermod_201.id == 201
    assert dp.usermod_202.id == 202
    assert dp._pal[201].id == 201 and dp._pal[202].id == 202


def test_device_palettes_name_collision_warns_and_keeps_both_in_pal():
    names = ["Default"] * 90
    names[80] = "Fire"
    names[81] = "fire"  # normalizes to the same attribute name as 80
    with pytest.warns(RuntimeWarning, match="name collision"):
        dp = DevicePalettes(names, {80: CUSTOM_A, 81: CUSTOM_B})
    assert 80 in dp._pal and 81 in dp._pal
    assert dp.fire.id == 80  # first one seen wins the attribute


def test_device_palettes_repr():
    dp = DevicePalettes(["Default"], {0: [], 200: CUSTOM_A})
    r = repr(dp)
    assert "1 palettes" in r
    assert "1 state-defined" in r


# ---------------------------------------------------------------------------
# DevicePalettes.build_distance_data() / nearest()
# ---------------------------------------------------------------------------


def _make_device_palettes(n: int) -> DevicePalettes:
    data = {
        200 - i: [[0, (i * 37) % 255, 0, 0], [255, (i * 53 + 40) % 255, 0, 255]]
        for i in range(n)
    }
    return DevicePalettes([], data)


def test_build_distance_data_calls_distance_once_per_direction():
    """build_distance_data() deliberately calls Palette.distance() in
    both directions for every unordered pair (n*(n-1) total, not
    n*(n-1)/2) -- see its docstring and the orientation-label regression
    test below for why the dedup'd version was wrong. This just confirms
    it's not calling more than that (e.g. re-deriving a direction's
    result more than once)."""
    dp = _make_device_palettes(6)
    calls = {"n": 0}
    original = Palette.distance

    def counting_distance(self, other):
        calls["n"] += 1
        return original(self, other)

    Palette.distance = counting_distance
    try:
        dp.build_distance_data()
    finally:
        Palette.distance = original

    n = len(dp._pal)
    assert calls["n"] == n * (n - 1)


def test_build_distance_data_labels_each_neighbor_from_its_own_perspective():
    """Regression: build_distance_data() used to compute each unordered
    pair's best orientation once (from the lower-id palette's
    perspective) and copy that same {name, merge_point} dict into *both*
    palettes' neighbor lists. The `d` value is correct either way, but
    the orientation label -- and the rev flag(s) it implies -- is only
    meaningful from the perspective of whichever palette is listed
    first. A neighbor entry filed under palette P's own list must be
    phrased as P (or P reversed) merging into the neighbor, not the
    neighbor merging into P."""
    dp = _make_device_palettes(5)
    dp.build_distance_data()
    for pid, pal in dp._pal.items():
        for entry in dp.distance_data[pal.name]:
            # Palette.distance() carries the orientation label in
            # "description"; "name" is the neighbor palette's own name.
            assert entry["name"] == dp._pal[entry["id"]].name
            first_token = entry["description"].split("->")[0]
            assert first_token in (pal.name, f"rev({pal.name})")


def test_build_distance_data_caps_neighbors_at_top_n():
    dp = _make_device_palettes(8)
    assert dp.build_distance_data(top_n=3) is None  # results live on the object
    for name, neighbors in dp.distance_data.items():
        assert len(neighbors) <= 3
        # sorted ascending by distance
        assert [e["d"] for e in neighbors] == sorted(e["d"] for e in neighbors)


def test_build_distance_data_default_top_n_is_10():
    dp = _make_device_palettes(15)
    dp.build_distance_data()
    for neighbors in dp.distance_data.values():
        assert len(neighbors) <= 10


def test_nearest_reads_from_last_build_distance_data_call():
    dp = _make_device_palettes(5)
    dp.build_distance_data(top_n=5)
    name = next(iter(dp.distance_data))
    all_neighbors = dp.nearest(name)
    top_1 = dp.nearest(name, n=1)
    assert top_1 == all_neighbors[:1]


def test_build_distance_data_distance_data_by_id_predefined_before_build():
    """Same principle as distance_data itself: id-keyed, untrimmed
    distance_data_by_id (what a PaletteIndexStore BB cache is extracted
    from -- see Device.build_distance_data()) is a clear empty dict before
    build_distance_data() has ever run, not an AttributeError."""
    dp = _make_device_palettes(3)
    assert dp.distance_data_by_id == {}


def test_build_distance_data_populates_distance_data_by_id_untrimmed():
    """distance_data_by_id holds the FULL per-id neighbor list (not
    top_n-trimmed, not sorted) -- a top_n=2 build still exposes every
    other palette's entry here, since a PaletteIndexStore cache built at
    one top_n needs to stay valid for a later build at a different one."""
    dp = _make_device_palettes(6)
    dp.build_distance_data(top_n=2)
    for pid, entries in dp.distance_data_by_id.items():
        assert len(entries) == 5  # every OTHER palette, not capped at top_n


def test_cached_bb_skips_recomputing_pairs_where_both_ids_are_cached():
    """The actual BB/MM/BM split: pairs where BOTH ids are keys of
    cached_bb are never re-passed through Palette.distance() -- only
    pairs touching at least one id NOT in cached_bb are computed."""
    dp = _make_device_palettes(6)
    ids = list(dp._pal)
    bb_ids = ids[:4]  # pretend these 4 are "built-in"

    # First build with no cache -- also captures the real neighbor data
    # for the bb_ids, which is what a real caller would extract to build
    # a cache from (Device.build_distance_data() does exactly this).
    dp.build_distance_data()
    cached_bb = {pid: dp.distance_data_by_id[pid] for pid in bb_ids}

    original = Palette.distance
    calls = {"n": 0}

    def counting_distance(self, other):
        calls["n"] += 1
        return original(self, other)

    Palette.distance = counting_distance
    try:
        dp2 = _make_device_palettes(6)
        dp2.build_distance_data(cached_bb=cached_bb)
    finally:
        Palette.distance = original

    n = len(ids)
    bb = len(bb_ids)
    # Only pairs touching at least one non-bb id get computed, both
    # directions -- same n*(n-1) convention the existing "calls once per
    # direction" test uses, just restricted to the non-fully-cached pairs.
    assert calls["n"] == n * (n - 1) - bb * (bb - 1)


def test_cached_bb_reuses_exact_cached_entries_for_bb_pairs():
    """Not just fewer calls -- the reused entries for a fully-cached pair
    must be the SAME data the fresh computation would have produced (this
    is what makes it safe to skip recomputation at all)."""
    dp_full = _make_device_palettes(6)
    dp_full.build_distance_data()
    ids = list(dp_full._pal)
    bb_ids = ids[:4]
    cached_bb = {pid: dp_full.distance_data_by_id[pid] for pid in bb_ids}

    dp_cached = _make_device_palettes(6)
    dp_cached.build_distance_data(cached_bb=cached_bb)

    for pid in bb_ids:
        got = {(e["id"], e["d"]) for e in dp_cached.distance_data_by_id[pid]}
        want = {(e["id"], e["d"]) for e in dp_full.distance_data_by_id[pid]}
        assert got == want


def test_cached_bb_none_is_fully_backward_compatible():
    """Omitting cached_bb (the default) computes every pair fresh, exactly
    as build_distance_data() behaved before this parameter existed --
    covered concretely here since test_build_distance_data_calls_
    distance_once_per_direction already pins the exact call count with no
    cached_bb passed at all."""
    dp = _make_device_palettes(6)
    dp.build_distance_data(cached_bb=None)
    dp2 = _make_device_palettes(6)
    dp2.build_distance_data()
    assert dp.distance_data.keys() == dp2.distance_data.keys()


def test_distance_data_predefined_before_build():
    """Same principle as Device.palettes being pre-defined None: reading
    .distance_data (or calling .nearest()) before build_distance_data()
    has run should be a clear empty result, not an AttributeError."""
    dp = _make_device_palettes(3)
    assert dp.distance_data == {}
    assert dp.nearest("anything") == []


# ---------------------------------------------------------------------------
# 2026-08-25: version-aware custom/usermod palette id classification.
#
# Corrects a previously-stated "confirmed fact" (only ever checked against
# a single v16.0.1 device) that custom palettes always count down from
# id 200 -- pre-16.0.0 firmware counts down from 255 instead, and has no
# separate usermod id range at all. Confirmed via firmware/python-wled
# source and empirically validated against 5 real controllers (5/5 exact
# id matches) -- see
# wled-journal-2026-08-25-baseline-compat-fixes-designed.md.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ver,expected",
    [
        ("16.0.1", (16, 0, 1)),
        ("0.14.0", (0, 14, 0)),
        ("14.0.0", (14, 0, 0)),
        ("16.0.0-b1", (16, 0, 0)),
        ("16", (16, 0, 0)),
        (None, None),
        ("", None),
        ("not-a-version", None),
    ],
)
def test_parse_wled_version(ver, expected):
    assert _parse_wled_version(ver) == expected


@pytest.mark.parametrize(
    "version,expected",
    [
        (None, True),  # unknown -> default to the modern (16+) layout
        ((16, 0, 0), True),
        ((16, 0, 1), True),
        ((17, 0, 0), True),
        ((15, 0, 0), False),
        ((0, 14, 0), False),
    ],
)
def test_is_v16_plus(version, expected):
    assert _is_v16_plus(version) is expected


def test_classify_mutable_palette_ids_v16_plus_has_separate_usermod_range():
    ids = _classify_mutable_palette_ids(cpalcount=2, umpalcount=1, version=(16, 0, 1))
    assert ids == {200: "custom", 199: "custom", 255: "usermod"}


def test_classify_mutable_palette_ids_pre_v16_counts_down_from_255():
    # The actual regression this closes: pre-16 customs are NOT at 200-down.
    ids = _classify_mutable_palette_ids(cpalcount=3, umpalcount=5, version=(14, 0, 0))
    assert ids == {255: "custom", 254: "custom", 253: "custom"}


def test_classify_mutable_palette_ids_pre_v16_ignores_umpalcount():
    # No separate usermod range exists at all before 16.0.0 -- umpalcount
    # is simply not applicable, not "zero usermod palettes."
    ids = _classify_mutable_palette_ids(cpalcount=0, umpalcount=10, version=(15, 0, 0))
    assert ids == {}


def test_classify_mutable_palette_ids_usermod_capped_at_55():
    ids = _classify_mutable_palette_ids(cpalcount=0, umpalcount=999, version=(16, 0, 0))
    usermod_ids = {pid for pid, ptype in ids.items() if ptype == "usermod"}
    assert len(usermod_ids) == 55
    assert usermod_ids == set(range(201, 256))


def test_classify_mutable_palette_ids_unknown_version_defaults_to_v16_layout():
    ids = _classify_mutable_palette_ids(cpalcount=1, umpalcount=1, version=None)
    assert ids == {200: "custom", 255: "usermod"}


def test_palette_accepts_explicit_ptype_and_custom_base():
    # DevicePalettes (the only real caller) passes these through once it
    # knows the device's firmware version -- confirm Palette itself trusts
    # them over the id-range guess.
    p = Palette(255, "", CUSTOM_A, ptype="custom", custom_base=255)
    assert p.ptype == "custom"
    assert p.name == "custom_0"


def test_device_palettes_v16_device_matches_old_default_behavior():
    """A v16+ device (or a device with no version info at all) must keep
    behaving exactly like before this change -- customs at 200-down."""
    info = {"ver": "16.0.1", "cpalcount": 2, "umpalcount": 1}
    dp = DevicePalettes([], {200: CUSTOM_A, 199: CUSTOM_B, 255: CUSTOM_A}, info=info)
    assert dp._pal[200].ptype == "custom" and dp._pal[200].name == "custom_0"
    assert dp._pal[199].ptype == "custom" and dp._pal[199].name == "custom_1"
    assert dp._pal[255].ptype == "usermod" and dp._pal[255].name == "usermod_255"


def test_device_palettes_pre_v16_device_classifies_high_id_as_custom():
    """The actual regression test: on pre-16 firmware, a custom palette
    living at a high id (255-down, not 200-down) must be classified as
    'custom', not misread as a nonexistent/usermod id. This must FAIL
    against the pre-fix code, which always assumed 200-down customs and
    201+ usermod regardless of firmware version."""
    info = {"ver": "14.0.0", "cpalcount": 2, "umpalcount": 0}
    dp = DevicePalettes([], {255: CUSTOM_A, 254: CUSTOM_B}, info=info)
    assert dp._pal[255].ptype == "custom"
    assert dp._pal[255].name == "custom_0"
    assert dp._pal[254].ptype == "custom"
    assert dp._pal[254].name == "custom_1"


def test_device_palettes_no_info_falls_back_to_old_id_range_guess():
    """Backward compatibility: callers that don't pass `info` at all (the
    only shape that existed before this change) get exactly the old,
    version-blind id-range guess -- unchanged behavior."""
    dp = DevicePalettes(["Default"], {200: CUSTOM_A, 201: CUSTOM_B})
    assert dp._pal[200].name == "custom_0"
    assert dp._pal[201].name == "usermod_201"


def test_device_palettes_builtin_ids_with_info_do_not_warn():
    """Regression, 2026-08-25: DevicePalettes(..., info=...) used to warn
    'wasn't predicted by info.cpalcount/umpalcount' for EVERY built-in
    palette id -- id_ptypes only ever maps custom/usermod ids (see
    _classify_mutable_palette_ids()), it was never supposed to predict
    built-ins, so this fired for every single one of them (65-72
    RuntimeWarnings per real device, once Device.create() started
    building palettes unconditionally -- see device.py). A builtin id
    that falls inside the known static range (id < len(names), i.e.
    within device.palette_names) must NOT warn, even though it's not in
    id_ptypes -- only an id genuinely outside both the static range AND
    id_ptypes is a real anomaly worth surfacing (see the test right
    below, which still confirms that case still warns)."""
    names = ["pal_" + str(i) for i in range(16)]  # static_count == 16
    info = {"ver": "16.0.1", "cpalcount": 1, "umpalcount": 0}
    data = {i: CUSTOM_A for i in range(6, 16)}  # every builtin id, 6..15
    data[200] = CUSTOM_B  # one real custom, correctly predicted by cpalcount=1
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        dp = DevicePalettes(names, data, info=info)
    assert all(dp._pal[i].ptype == "builtin" for i in range(6, 16))
    assert dp._pal[200].ptype == "custom"


def test_device_palettes_unclassified_id_warns_and_falls_back():
    """A palx id the firmware-reported counts didn't predict (counts and
    palx data disagreeing) shouldn't be dropped -- fall back to the old
    id-range guess and surface the anomaly via a warning."""
    info = {"ver": "16.0.1", "cpalcount": 0, "umpalcount": 0}
    with pytest.warns(RuntimeWarning, match="wasn't predicted"):
        dp = DevicePalettes([], {200: CUSTOM_A}, info=info)
    assert dp._pal[200].ptype == "custom"
    assert dp._pal[200].name == "custom_0"
