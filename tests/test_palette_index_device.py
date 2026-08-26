"""End-to-end coverage for the PaletteIndexStore fast/slow palette-index
paths (setup_palette_index()/update_palettes()/build_distance_data()
on Device), 2026-08-25 -- previously zero, this is entirely new. Needs the
fake_wled fixture (device I/O), unlike test_palette_index.py's pure
store-level tests.

Builds a more REALISTIC fake blob than most of test_device.py bothers
with: a full state_defined+builtin static block (make_json_blob()'s
default "palettes" list is only 3 entries, unrealistically short for
exercising page-position arithmetic), because setup_palette_index()'s
first_mutable_page detection and update_palettes()'s page-skipping
both depend on there being enough static entries to actually span
multiple pages.
"""

import pytest

from wled_control.boundary_finder import DeviceIdentity
from wled_control.device import Device
from wled_control.models import DevicePalettes, Palette
from wled_control.palette_index import PaletteIndexStore

from conftest import make_json_blob


def _make_indexed_blob(
    ip: str,
    n_builtin: int = 10,
    custom_ids: dict | None = None,
    per_page: int = 4,
    ver: str | None = None,
    cpalcount: int | None = None,
    umpalcount: int | None = None,
) -> tuple[dict, int]:
    """A fake /json + /json/palx blob with a realistic dense
    state_defined(6) + builtin(n_builtin) static block, ascending id
    order (matching real device pagination -- see conftest.py's
    _build_palx_page), plus whatever `custom_ids` ({id: raw_stops}) are
    given -- pass ids near 200/255 with a gap below the static block to
    exercise the "downward from 200 (or 255 pre-16)" real layout rather
    than a dense synthetic range. Returns (blob, static_count).
    """
    blob = make_json_blob(ip)
    static_count = 6 + n_builtin
    blob["palettes"] = [f"pal_{i}" for i in range(static_count)]
    entries: dict[int, list] = {i: [] for i in range(6)}  # state_defined, content unused
    for i in range(6, static_count):
        entries[i] = [[0, i % 256, (i * 3) % 256, (i * 7) % 256], [255, (i * 5) % 256, 0, 0]]
    if custom_ids:
        entries.update(custom_ids)
    blob["_palx_entries"] = entries
    blob["_palx_per_page"] = per_page
    if ver is not None:
        blob["info"]["ver"] = ver
    if cpalcount is not None:
        blob["info"]["cpalcount"] = cpalcount
    if umpalcount is not None:
        blob["info"]["umpalcount"] = umpalcount
    return blob, static_count


class _PageSpy:
    """Wraps Device._fetch_palx_page to record every page index requested,
    without changing its behavior -- for asserting the fast path actually
    fetches fewer pages than the slow path."""

    def __init__(self, monkeypatch):
        self.pages: list[int] = []
        original = Device._fetch_palx_page

        async def spy(self_device, page):
            self.pages.append(page)
            return await original(self_device, page)

        monkeypatch.setattr(Device, "_fetch_palx_page", spy)


# ---------------------------------------------------------------------------
# setup_palette_index() -- slow path
# ---------------------------------------------------------------------------


async def test_setup_palette_index_records_first_mutable_page(fake_wled, tmp_path):
    ip = "10.0.1.10"
    blob, static_count = _make_indexed_blob(
        ip, n_builtin=10, custom_ids={200: [[0, 1, 2, 3]], 199: [[0, 4, 5, 6]]}, per_page=4,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    d = await Device.create(ip, palette_index_store=store)

    identity = d._palette_identity()
    entry = store.get(identity)
    assert entry["static_count"] == static_count == 16
    # 16 static entries + 2 custom (199, 200) = 18 entries, per_page=4 ->
    # pages [0-3][4-7][8-11][12-15][199,200]; the mutable pair lands on
    # page 4 (matches static_count // per_page == 16 // 4 == 4, no gap
    # inside the static range itself -- see the module docstring).
    assert entry["first_mutable_page"] == 4
    assert set(entry["builtin_data"].keys()) == set(range(6, 16))
    assert 200 not in entry["builtin_data"] and 0 not in entry["builtin_data"]
    assert isinstance(d.palettes, DevicePalettes)
    assert d.palettes._pal[200].ptype == "custom"
    assert d.palettes._pal[10].ptype == "builtin"


async def test_setup_palette_index_no_mutable_palettes_points_past_last_page(fake_wled, tmp_path):
    ip = "10.0.1.11"
    blob, static_count = _make_indexed_blob(ip, n_builtin=10, custom_ids=None, per_page=4)
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    d = await Device.create(ip, palette_index_store=store)

    entry = store.get(d._palette_identity())
    # 16 static entries / per_page 4 == exactly 4 pages (0-3), so
    # first_mutable_page should point past them, at page 4.
    assert entry["first_mutable_page"] == 4
    assert d.palettes._pal == {} or all(p.ptype == "builtin" for p in d.palettes._pal.values())


# ---------------------------------------------------------------------------
# update_palettes() -- fast path
# ---------------------------------------------------------------------------


async def test_fast_path_fetches_far_fewer_pages_than_slow_path(fake_wled, tmp_path, monkeypatch):
    ip = "10.0.1.12"
    blob, static_count = _make_indexed_blob(
        ip, n_builtin=30, custom_ids={200: [[0, 1, 2, 3]], 199: [[0, 4, 5, 6]]}, per_page=4,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    spy = _PageSpy(monkeypatch)
    await Device.create(ip, palette_index_store=store)
    slow_path_pages = len(spy.pages)
    assert slow_path_pages == 10  # 36 static + 2 custom == 38 entries / 4 per page == 10 pages

    spy2 = _PageSpy(monkeypatch)
    d2 = await Device.create(ip, palette_index_store=store)
    fast_path_pages = len(spy2.pages)

    assert fast_path_pages < slow_path_pages
    assert fast_path_pages == 1  # first_mutable_page's single page covers both customs
    assert d2.palettes._pal[200].ptype == "custom"
    assert d2.palettes._pal[199].ptype == "custom"


async def test_fast_path_output_matches_slow_path_output(fake_wled, tmp_path):
    """The single most valuable test here (per the design doc): a device
    indexed via the fast path (cache hit, partial fetch) must classify
    and expose the exact same palette data as a from-scratch slow-path
    build would -- same ids, same ptypes, same raw gradient stops."""
    ip = "10.0.1.13"
    blob, static_count = _make_indexed_blob(
        ip,
        n_builtin=20,
        custom_ids={200: [[0, 9, 9, 9]], 199: [[0, 8, 8, 8]], 198: [[0, 7, 7, 7]]},
        per_page=5,
    )
    fake_wled._blobs[ip] = blob
    slow_store = PaletteIndexStore(tmp_path / "slow.json")
    fast_store = PaletteIndexStore(tmp_path / "fast.json")

    # A device that only ever does the full walk (fresh store every time).
    d_slow = await Device.create(ip, palette_index_store=slow_store)

    # A device that warms the cache via one create(), then reconnects
    # (fresh Device, same identity/store) and goes through the fast path.
    await Device.create(ip, palette_index_store=fast_store)
    d_fast = await Device.create(ip, palette_index_store=fast_store)

    # Compare everything EXCEPT state_defined ids (0-5): the fast path
    # deliberately never re-fetches those (their content is unused
    # regardless -- see update_palettes()'s docstring), so
    # d_fast.palette_data legitimately lacks them while d_slow.palette_data
    # (a real page-0-onward walk) has them. Confirm that's the ONLY
    # difference, then compare the part that actually matters (_pal, which
    # never includes state_defined ids in the first place either way).
    assert {k: v for k, v in d_fast.palette_data.items() if k >= 6} == {
        k: v for k, v in d_slow.palette_data.items() if k >= 6
    }
    assert set(d_slow.palette_data) - set(d_fast.palette_data) <= set(range(6))
    assert set(d_fast.palettes._pal) == set(d_slow.palettes._pal)
    for pid in d_slow.palettes._pal:
        assert d_fast.palettes._pal[pid].ptype == d_slow.palettes._pal[pid].ptype
        assert d_fast.palettes._pal[pid].name == d_slow.palettes._pal[pid].name
        assert d_fast.palettes._pal[pid]._raw == d_slow.palettes._pal[pid]._raw


async def test_fast_path_discards_stale_first_page_entries_below_static_count(fake_wled, tmp_path):
    """The boundary page (the one first_mutable_page points at) can
    legitimately contain a few static entries right before the first
    mutable one -- the fast path must discard those (already cached),
    not double-count or corrupt them."""
    ip = "10.0.1.14"
    # 16 static + 2 custom == 18 entries, per_page=5 -> pages of 5,5,5,3;
    # the boundary page (index 3, ids [15?]) straddles static/mutable:
    # page 3 holds the last static id (15) plus both customs.
    blob, static_count = _make_indexed_blob(
        ip, n_builtin=10, custom_ids={200: [[0, 1, 1, 1]], 199: [[0, 2, 2, 2]]}, per_page=5,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    await Device.create(ip, palette_index_store=store)  # slow path, warms cache
    entry = store.get(DeviceIdentity(mac=blob["info"]["mac"], ip=ip))
    assert entry["first_mutable_page"] == 3

    d2 = await Device.create(ip, palette_index_store=store)  # fast path
    assert set(d2.palette_data) & {199, 200} == {199, 200}
    assert 15 in d2.palettes._pal  # from cached builtin_data, not corrupted
    assert d2.palettes._pal[15].ptype == "builtin"


# ---------------------------------------------------------------------------
# Firmware upgrade -> static_count change forces slow-path fallback
# ---------------------------------------------------------------------------


async def test_static_count_change_forces_full_reindex(fake_wled, tmp_path):
    ip = "10.0.1.15"
    blob, static_count = _make_indexed_blob(
        ip, n_builtin=10, custom_ids={200: [[0, 1, 1, 1]]}, per_page=4,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    await Device.create(ip, palette_index_store=store)
    identity = DeviceIdentity(mac=blob["info"]["mac"], ip=ip)
    assert store.get(identity)["static_count"] == 16

    # Simulate a firmware upgrade: one more built-in palette appears, and
    # the palx data at those ids shifts too (mirrors a real static-block
    # shift, not just a name-list change).
    blob["palettes"] = [f"pal_{i}" for i in range(17)]
    blob["_palx_entries"][16] = [[0, 1, 2, 3]]
    # Custom now sits one id lower than before -- irrelevant to this
    # test's assertion, just keeping the fixture internally consistent.

    d2 = await Device.create(ip, palette_index_store=store)

    assert store.get(identity)["static_count"] == 17
    assert 16 in d2.palettes._pal and d2.palettes._pal[16].ptype == "builtin"
    assert d2.palettes._pal[200].ptype == "custom"


# ---------------------------------------------------------------------------
# Pre-16 vs 16+ id-base transition (custom base 255-down vs 200-down)
# ---------------------------------------------------------------------------


async def test_pre_v16_custom_ids_indexed_and_classified_correctly(fake_wled, tmp_path):
    ip = "10.0.1.16"
    blob, static_count = _make_indexed_blob(
        ip,
        n_builtin=10,
        custom_ids={255: [[0, 1, 1, 1]], 254: [[0, 2, 2, 2]]},
        per_page=4,
        ver="14.0.0",
        cpalcount=2,
        umpalcount=0,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    d = await Device.create(ip, palette_index_store=store)

    assert d.palettes._pal[255].ptype == "custom"
    assert d.palettes._pal[255].name == "custom_0"
    assert d.palettes._pal[254].ptype == "custom"
    assert d.palettes._pal[254].name == "custom_1"

    # Fast path (reconnect) must classify identically.
    d2 = await Device.create(ip, palette_index_store=store)
    assert d2.palettes._pal[255].ptype == "custom"
    assert d2.palettes._pal[254].ptype == "custom"


async def test_synthetic_pre16_to_16plus_upgrade_crossing_id_base_boundary(fake_wled, tmp_path):
    """Untested territory per the design doc (no real device in the
    user's fleet has been observed upgrading across this boundary) --
    synthetic coverage for a firmware upgrade that crosses 16.0.0,
    changing static_count AND the custom-id base (255-down -> 200-down)
    at once. The existing static_count-changed check must force a full
    slow-path fallback, which then re-classifies correctly under the NEW
    id base rather than keeping the stale pre-16 interpretation."""
    ip = "10.0.1.17"
    blob, static_count = _make_indexed_blob(
        ip,
        n_builtin=10,  # pre-16: 65 real builtins on real hardware; kept small here for a fast test
        custom_ids={255: [[0, 1, 1, 1]], 254: [[0, 2, 2, 2]]},
        per_page=4,
        ver="14.0.0",
        cpalcount=2,
        umpalcount=0,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")
    await Device.create(ip, palette_index_store=store)
    identity = DeviceIdentity(mac=blob["info"]["mac"], ip=ip)
    assert store.get(identity)["static_count"] == 16

    # Upgrade across 16.0.0: one more built-in appears (static_count
    # changes, forcing reindex) AND customs move to the 200-down base.
    blob["info"]["ver"] = "16.0.1"
    blob["palettes"] = [f"pal_{i}" for i in range(17)]
    blob["_palx_entries"][16] = [[0, 9, 9, 9]]
    del blob["_palx_entries"][255]
    del blob["_palx_entries"][254]
    blob["_palx_entries"][200] = [[0, 1, 1, 1]]
    blob["_palx_entries"][199] = [[0, 2, 2, 2]]

    d2 = await Device.create(ip, palette_index_store=store)

    assert store.get(identity)["static_count"] == 17
    assert d2.palettes._pal[200].ptype == "custom"
    assert d2.palettes._pal[200].name == "custom_0"
    assert d2.palettes._pal[199].ptype == "custom"
    assert 255 not in d2.palettes._pal


# ---------------------------------------------------------------------------
# Device.build_distance_data() -- BB/MM/BM cache split
# ---------------------------------------------------------------------------


async def test_setup_palette_index_establishes_bb_distance_on_first_create(
    fake_wled, tmp_path, monkeypatch
):
    """2026-08-25 (later still, per explicit request): setup_palette_index()
    -- the slow path, which the very first create() for a device always
    goes through -- now folds in build_distance_data(top_n=10) itself, so
    the bb_distance cache (and this instance's own .neighbors, including
    for whatever mutable palettes exist at setup time) is established
    from the FIRST create(), not only starting with a second connect.

    2026-08-26 (per explicit request, a further correction): update_palettes()
    -- the fast path every SUBSEQUENT create() goes through -- now also
    ends every call with its own build_distance_data(top_n=10), not just
    when asked explicitly, so a reconnect's returned object is immediately
    complete (every palette's .neighbors populated, builtin AND custom)
    with no second call a caller has to remember to make. What "fast"
    still means: built-in x built-in (BB) pairs are served from the
    cache (zero .distance() calls), only pairs touching a mutable palette
    are genuinely recomputed."""
    ip = "10.0.1.18"
    blob, static_count = _make_indexed_blob(
        ip, n_builtin=10, custom_ids={200: [[0, 1, 1, 1]], 199: [[0, 2, 2, 2]]}, per_page=4,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    original = Palette.distance
    calls = {"n": 0}

    def counting_distance(self, other):
        calls["n"] += 1
        return original(self, other)

    monkeypatch.setattr(Palette, "distance", counting_distance)

    d1 = await Device.create(ip, palette_index_store=store)
    n = len(d1.palettes._pal)  # 10 builtin + 2 custom == 12
    assert n == 12
    # create() itself paid the full distance computation -- every pair,
    # both directions, nothing cached yet at this point.
    assert calls["n"] == n * (n - 1)  # 132

    identity = d1._palette_identity()
    entry = store.get(identity)
    assert entry["bb_top_n"] == 10
    assert set(entry["bb_distance"]) == {
        pid for pid, pal in d1.palettes._pal.items() if pal.ptype == "builtin"
    }
    # Neighbors are already populated on d1's own palettes -- both
    # builtin (from the BB block) and custom (this instance's own MM/BM
    # result), since this DevicePalettes instance is the one
    # build_distance_data() actually ran against.
    assert d1.palettes._pal[6].neighbors
    assert d1.palettes._pal[200].neighbors

    # A reconnect (fresh Device + fresh DevicePalettes, same store) goes
    # through the fast path (update_palettes()) -- which now ALWAYS ends
    # with its own build_distance_data(top_n=10) call, so d2 comes back
    # with every palette's .neighbors already populated, no separate call
    # needed. Only pairs touching a mutable palette (200, 199) should
    # actually get (re)computed -- the built-in x built-in pairs are
    # served from the cache.
    calls["n"] = 0
    d2 = await Device.create(ip, palette_index_store=store)
    reconnect_call_count = calls["n"]

    bb = 10
    expected = n * (n - 1) - bb * (bb - 1)  # 132 - 90 == 42
    assert reconnect_call_count == expected

    assert d2.palettes._pal[6].neighbors    # builtin, from the cached BB block
    assert d2.palettes._pal[200].neighbors  # custom, freshly recomputed
    assert d2.palettes._pal[199].neighbors  # custom, freshly recomputed


async def test_bb_distance_cache_stores_only_top_n_not_full_block(fake_wled, tmp_path):
    """The bug report this was built to fix: caching every built-in x
    built-in pairwise distance is pure waste -- only each id's top_n
    nearest OTHER built-ins is ever consulted (build_distance_data()'s own
    final trim), so nothing more should ever hit disk. Checked straight
    off create() now, since setup_palette_index() establishes this
    automatically at its own default top_n (10)."""
    ip = "10.0.1.20"
    blob, static_count = _make_indexed_blob(ip, n_builtin=20, per_page=6)
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    d = await Device.create(ip, palette_index_store=store)

    identity = d._palette_identity()
    entry = store.get(identity)
    assert entry["bb_top_n"] == 10
    assert entry["bb_distance"]
    for pid, neighbor_entries in entry["bb_distance"].items():
        # 19 other builtins exist (20 - 1) -- more than top_n=10, so every
        # id's cached list should be trimmed down to exactly 10, not left
        # at the full 19.
        assert len(neighbor_entries) == 10
        assert neighbor_entries == sorted(neighbor_entries, key=lambda e: e["d"])


async def test_build_distance_data_recomputes_when_requested_top_n_exceeds_cache(
    fake_wled, tmp_path, monkeypatch
):
    """A cache built at some top_n is NOT sufficient for a later, LARGER
    top_n request -- the cached ids might be missing a built-in that
    would now qualify. Must be detected and force a full recompute (not
    silently return an under-filled result), then re-cache at the new,
    larger top_n. create() itself establishes the cache at top_n=10
    (setup_palette_index()'s own default), so this exercises a request
    above that."""
    ip = "10.0.1.21"
    blob, static_count = _make_indexed_blob(ip, n_builtin=20, per_page=6)
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    d1 = await Device.create(ip, palette_index_store=store)
    n = len(d1.palettes._pal)  # 20, all builtin

    identity = d1._palette_identity()
    assert store.get(identity)["bb_top_n"] == 10  # established by create() itself

    original = Palette.distance
    calls = {"n": 0}

    def counting_distance(self, other):
        calls["n"] += 1
        return original(self, other)

    monkeypatch.setattr(Palette, "distance", counting_distance)

    # Reconnect, ask for a LARGER top_n than what's cached (10) -- the
    # cache must be treated as insufficient, forcing a full recompute
    # rather than silently returning only 10 neighbors per id.
    d2 = await Device.create(ip, palette_index_store=store)
    calls["n"] = 0
    await d2.build_distance_data(store=store, top_n=15)
    assert calls["n"] == n * (n - 1)  # full recompute, cache was insufficient

    entry = store.get(identity)
    assert entry["bb_top_n"] == 15
    for neighbor_entries in entry["bb_distance"].values():
        assert len(neighbor_entries) == 15

    # And a THIRD connect at a top_n <= the now-cached 15 should go back
    # to being served from cache (no full recompute needed).
    d3 = await Device.create(ip, palette_index_store=store)
    calls["n"] = 0
    await d3.build_distance_data(store=store, top_n=5)
    assert calls["n"] == 0  # every id is builtin here, so 0 pairs need computing


async def test_create_auto_populates_all_neighbors_including_custom(fake_wled, tmp_path):
    """2026-08-26 (per explicit request, correcting the original bug
    report's fix): every create() -- first connect or a hundredth --
    comes back with EVERY palette's .neighbors populated, built-in AND
    custom/usermod, with no separate call needed. Built-in neighbors are
    a cheap cached-dict lookup (the built-in x built-in block never
    changes); custom-palette neighbors are recomputed fresh against
    whatever mutable palettes actually exist on THIS connect, since that
    set is exactly the thing that can change between connects and so
    can't be cached the way the built-in block can."""
    ip = "10.0.1.22"
    blob, static_count = _make_indexed_blob(
        ip, n_builtin=15, custom_ids={200: [[0, 1, 1, 1]]}, per_page=5,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    await Device.create(ip, palette_index_store=store)  # slow path, establishes the cache

    # Fresh Device, same store -- fast path (update_palettes()).
    d2 = await Device.create(ip, palette_index_store=store)

    some_builtin_id = next(
        pid for pid, pal in d2.palettes._pal.items() if pal.ptype == "builtin"
    )
    builtin_pal = d2.palettes._pal[some_builtin_id]
    assert builtin_pal.neighbors  # populated, no explicit call needed
    assert len(builtin_pal.neighbors) <= 10  # setup_palette_index()'s own default top_n

    # Custom palettes are ALSO already populated -- update_palettes() now
    # always ends with its own build_distance_data() call, recomputing
    # fresh for whatever mutable palettes exist on this connect, rather
    # than leaving them empty for a caller to notice and separately fix.
    custom_pal = d2.palettes._pal[200]
    assert custom_pal.neighbors


async def test_first_create_already_establishes_neighbors(fake_wled, tmp_path):
    """The very first create() for a device now goes through
    setup_palette_index(), which folds in build_distance_data(top_n=10)
    itself -- so even a device that's never had build_distance_data()
    called on it explicitly gets populated .neighbors immediately,
    for every palette present at that point (builtin AND whatever
    mutable palettes already exist), not just starting from a second
    connect."""
    ip = "10.0.1.23"
    blob, static_count = _make_indexed_blob(
        ip, n_builtin=10, custom_ids={200: [[0, 3, 3, 3]]}, per_page=4,
    )
    fake_wled._blobs[ip] = blob
    store = PaletteIndexStore(tmp_path / "palette_index.json")

    d = await Device.create(ip, palette_index_store=store)

    assert all(pal.neighbors for pal in d.palettes._pal.values())
    assert store.get(d._palette_identity()).get("bb_distance") is not None


async def test_build_distance_data_raises_if_palettes_not_built(fake_wled, tmp_path):
    ip = "10.0.1.19"
    blob = make_json_blob(ip)
    fake_wled._blobs[ip] = blob
    d = Device(
        ip=ip, _base=blob, named_offsets=None, _fxdata=blob["fxdata"], _presets=blob["presets"],
    )
    with pytest.raises(RuntimeError, match="palettes"):
        await d.build_distance_data()
