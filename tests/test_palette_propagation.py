import warnings

import pytest

from wled_conductor.device import Device
from wled_conductor.installation import Installation
from conftest import make_json_blob
from wled_conductor.palette_defs import BUILTIN_PALETTES


FAKE_INSTALL = {
    "c0": {"ip": "10.0.3.10"},
    "c1": {"ip": "10.0.3.11"},
}


async def create_installation(cfg, tmp_path, **kwargs):
    """Installation.create(), always with an isolated synced-palette store.

    Without an explicit synced_palette_store_path, Installation.create()
    defaults to the real ~/.wled_conductor/synced_palettes.json -- every
    call here must pass a per-test tmp_path instead (mirrors
    test_preset_sync.py's create_installation() for the same reason).
    """
    kwargs.setdefault("synced_palette_store_path", tmp_path / "synced_palettes.json")
    return await Installation.create(cfg, **kwargs)


# ---------------------------------------------------------------------------
# Device.write_custom_palette() / custom_palette_base / custom_palette_max
# ---------------------------------------------------------------------------


async def test_write_custom_palette_uploads_correct_filename_and_body(fake_wled):
    ip = "10.0.3.20"
    fake_wled._blobs[ip] = make_json_blob(ip)
    d = await Device.create(ip)

    await d.write_custom_palette(198, [[0, 10, 20, 30], [128, 40, 50, 60]])

    upload = fake_wled._blobs[ip]["_uploaded_palettes"][-1]
    assert upload["filename"] == "palette2.json"  # 200 - 198
    import json

    body = json.loads(upload["body"])
    assert body["palette"] == [0, 10, 20, 30, 128, 40, 50, 60, 255, 40, 50, 60]
    assert d.info["cpalcount"] == 3  # 200 - 198 + 1


async def test_overwriting_a_lower_slot_keeps_the_custom_palette_count(fake_wled):
    ip = "10.0.3.25"
    fake_wled._blobs[ip] = make_json_blob(ip)
    fake_wled._blobs[ip]["info"]["cpalcount"] = 3
    d = await Device.create(ip)

    await d.write_custom_palette(200, [[0, 1, 2, 3]])

    assert d.info["cpalcount"] == 3


async def test_write_custom_palette_rejects_id_above_base(fake_wled):
    ip = "10.0.3.21"
    fake_wled._blobs[ip] = make_json_blob(ip)
    d = await Device.create(ip)

    with pytest.raises(ValueError, match="above this device's base"):
        await d.write_custom_palette(201, [[0, 1, 2, 3]])


async def test_custom_palette_base_legacy_pre16(fake_wled):
    ip = "10.0.3.22"
    blob = make_json_blob(ip)
    blob["info"]["ver"] = "0.14.4"
    fake_wled._blobs[ip] = blob
    d = await Device.create(ip)

    assert d.custom_palette_base == 255


async def test_custom_palette_base_defaults_to_v16_plus_on_unknown_version(fake_wled):
    ip = "10.0.3.23"
    fake_wled._blobs[ip] = make_json_blob(ip)
    d = await Device.create(ip)

    assert d.custom_palette_base == 200


@pytest.mark.parametrize(
    "arch, expected",
    [("esp8266", 10), ("ESP8266", 10), ("esp32", 129), ("esp32s3", 129), (None, 129)],
)
async def test_custom_palette_max_by_platform(fake_wled, arch, expected):
    ip = "10.0.3.24"
    blob = make_json_blob(ip)
    if arch is not None:
        blob["info"]["arch"] = arch
    fake_wled._blobs[ip] = blob
    d = await Device.create(ip)

    assert d.custom_palette_max == expected


# ---------------------------------------------------------------------------
# Installation.push_palette()
# ---------------------------------------------------------------------------


STOPS = [[0, 10, 20, 30], [255, 40, 50, 60]]
NAMES_16 = [p.name for p in BUILTIN_PALETTES]


def _blob(ip: str, cpalcount: int = 0, ver: str = "16.0.1") -> dict:
    """A controller reporting WLED's real palette list for `ver`."""
    blob = make_json_blob(ip)
    blob["info"].update({"ver": ver, "cpalcount": cpalcount, "umpalcount": 0})
    blob["palettes"] = NAMES_16 if ver.startswith("16") else NAMES_16[:-1]
    base = 200 if ver.startswith("16") else 255
    blob["_palx_entries"] = {base - n: [[0, n, n, n], [255, n, n, n]] for n in range(cpalcount)}
    return blob


async def _installation(fake_wled, tmp_path, c0=None, c1=None):
    fake_wled._blobs["10.0.3.10"] = c0 or _blob("10.0.3.10")
    fake_wled._blobs["10.0.3.11"] = c1 or _blob("10.0.3.11")
    return await create_installation(FAKE_INSTALL, tmp_path)


async def test_push_palette_unknown_target_raises_keyerror(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(KeyError, match="c9"):
        await install.push_palette(STOPS, "dusk", targets=["c9"])


async def test_push_palette_empty_targets_raises_valueerror(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(ValueError, match="empty"):
        await install.push_palette(STOPS, "dusk", targets=[])


async def test_push_palette_auto_picks_lowest_simultaneously_free_slot(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path, _blob("10.0.3.10", 2), _blob("10.0.3.11", 5))

    with pytest.warns(RuntimeWarning, match="3-slot gap"):
        result = await install.push_palette(STOPS, "dusk")

    assert (result["slot"], result["ids"]) == (5, {"c0": 195, "c1": 195})
    assert set(result["succeeded"]) == {"c0", "c1"}
    assert result["failed"] == {}
    assert result["palette"] == install.palettes.Dusk


async def test_push_palette_explicit_slot_used_verbatim(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    with pytest.warns(RuntimeWarning, match="gap"):
        result = await install.push_palette(STOPS, "dusk", slot=50)
    assert result["ids"] == {"c0": 150, "c1": 150}


async def test_push_palette_refreshes_local_cache(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    result = await install.push_palette(STOPS, "dusk", targets=["c0"])

    assert install.c0.palettes.gradient(install.palettes.Dusk).stops == STOPS
    assert install.c0.palettes.id_of(install.palettes["dusk"]) == 200
    assert result["succeeded"] == ["c0"]


async def test_push_palette_records_synced_store(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    await install.push_palette(STOPS, "dusk")

    store = install._synced_palettes
    assert store.is_synced(0) and store.all_slots() == [0]
    assert {e["name"] for e in store.devices_for(0).values()} == {"dusk"}
    assert store.names_for(install.identity_by_ctrl["c0"].key) == {0: "dusk"}


async def test_push_palette_unnamed_is_custom_slot(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    result = await install.push_palette(STOPS, "")
    assert result["palette"] == install.palettes.Custom0
    assert install.c0.palettes.synced == {200}


async def test_push_palette_spans_firmware_eras_at_one_slot(fake_wled, tmp_path):
    """Pre-16 and 16+ number the same slot differently; the palette's
    value resolves to each controller's own id."""
    install = await _installation(
        fake_wled, tmp_path, _blob("10.0.3.10", 1), _blob("10.0.3.11", 0, ver="0.15.3")
    )
    with pytest.warns(RuntimeWarning, match="gap"):
        result = await install.push_palette(STOPS, "dusk")

    assert (result["slot"], result["ids"]) == (1, {"c0": 199, "c1": 254})
    install.seg(seg_id=0, pal=install.palettes.Dusk)
    assert install.c0.state.seg[0].pal == 199
    assert install.c1.state.seg[0].pal == 254
    uploads = [u["filename"] for ip in ("10.0.3.10", "10.0.3.11") for u in fake_wled._blobs[ip]["_uploaded_palettes"]]
    assert uploads == ["palette1.json", "palette1.json"]


async def test_synced_palettes_compare_equal_across_controllers_in_drift(fake_wled, tmp_path):
    from wled_conductor.segment_diff import DiffKind, diff_segments

    install = await _installation(
        fake_wled, tmp_path, _blob("10.0.3.10", 0), _blob("10.0.3.11", 0, ver="0.15.3")
    )
    await install.push_palette(STOPS, "dusk")
    a, b = install.c0.state.seg[0], install.c1.state.seg[0]
    a.pal, b.pal = 200, 255
    ctx_a, ctx_b = install.c0.diff_context(), install.c1.diff_context()
    assert ctx_a.palette_identity(200) == ctx_b.palette_identity(255) == "Dusk"
    assert "pal" not in diff_segments(a, b, DiffKind.LOOK, ctx_a, ctx_b)


@pytest.mark.parametrize(
    "name,match",
    [("Lava", "is a built-in palette"), ("red & blue", "is a built-in palette"),
     ("traffic light", "is a built-in palette"), ("custom 3", "names an unnamed palette's slot"),
     ("***", "no letters or digits")],
)
async def test_push_palette_refuses_names_that_read_as_other_palettes(fake_wled, tmp_path, name, match):
    # Pre-16 controllers: Traffic Light is still refused, as a 16.0 built-in.
    install = await _installation(
        fake_wled, tmp_path, _blob("10.0.3.10", ver="0.15.3"), _blob("10.0.3.11", ver="0.15.3")
    )
    with pytest.raises(ValueError, match=match):
        await install.push_palette(STOPS, name)
    assert "_uploaded_palettes" not in fake_wled._blobs["10.0.3.10"]


async def test_pushing_a_synced_name_again_replaces_it_in_its_slot(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    await install.push_palette(STOPS, "dusk")
    await install.push_palette(STOPS, "dawn")
    result = await install.push_palette([[0, 1, 1, 1], [255, 2, 2, 2]], "Dusk")
    assert result["slot"] == 0
    assert install.c1.palettes.gradient(install.palettes.Dusk).stops == [[0, 1, 1, 1], [255, 2, 2, 2]]


async def test_an_explicit_slot_moves_a_synced_name(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    await install.push_palette(STOPS, "dusk")
    await install.push_palette(STOPS, "dusk", slot=1)
    assert install.c0.palettes.id_of(install.palettes.Dusk) == 199
    assert install.c0.palettes[200] == install.palettes.Custom0
    assert install._synced_palettes.all_slots() == [1]


async def test_a_name_at_different_slots_needs_an_explicit_slot(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    await install.push_palette(STOPS, "dusk", targets=["c0"])
    await install.push_palette(STOPS, "other", targets=["c1"])
    await install.push_palette(STOPS, "dusk", targets=["c1"])
    with pytest.raises(ValueError, match="different slots"):
        await install.push_palette(STOPS, "dusk")


async def test_a_names_slot_taken_on_another_target_is_refused(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path, c1=_blob("10.0.3.11", 1))
    await install.push_palette(STOPS, "dusk", targets=["c0"])
    with pytest.raises(ValueError, match="holds another palette on \\['c1'\\]"):
        await install.push_palette(STOPS, "dusk")


async def test_push_palette_refuses_a_slot_past_the_custom_range(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    with pytest.raises(ValueError, match="outside c0's custom-palette range"):
        await install.push_palette(STOPS, "dusk", slot=129)


async def test_push_palette_esp8266_cap_fails_only_that_device(fake_wled, tmp_path):
    # c1 is an ESP8266 already holding 9 of its 10 slots; slot 10 is an
    # 11th, over its cap.
    blob_esp8266 = _blob("10.0.3.11", 9)
    blob_esp8266["info"]["arch"] = "esp8266"
    install = await _installation(fake_wled, tmp_path, _blob("10.0.3.10", 2), blob_esp8266)

    with pytest.warns(RuntimeWarning, match="gap"):
        result = await install.push_palette(STOPS, "dusk", slot=10)

    assert result["succeeded"] == ["c0"]
    assert "c1" in result["failed"]
    assert "esp8266" in result["failed"]["c1"].lower()


# ---------------------------------------------------------------------------
# Resolving palette values
# ---------------------------------------------------------------------------


async def test_a_palette_one_controller_lacks_fails_before_anything_is_queued(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    await install.push_palette(STOPS, "dusk", targets=["c0"])
    with pytest.raises(ValueError, match="Dusk isn't on c1") as e:
        install.pal(install.palettes.Dusk)
    assert 'await inst.propagate_palette("c0", 200, targets=["c1"])' in str(e.value)
    assert install.c0.state.tocommand() == {}


async def test_builtin_palettes_resolve_on_every_controller(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path, c1=_blob("10.0.3.11", ver="0.15.3"))
    install.pal(install.palettes.Lava, seg_id=0)
    assert [c.state.seg[0].pal for c in install.ctrl] == [8, 8]
    with pytest.raises(ValueError, match="doesn't report TrafficLight"):
        install.pal(install.palettes.TrafficLight)


async def test_device_set_pal_takes_a_value_or_an_id(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    install.c0.set_pal(install.palettes.Ocean, seg_id=0).set_pal(3, seg_id=1)
    assert [s.pal for s in install.c0.state.seg] == [9, 3]


# ---------------------------------------------------------------------------
# Installation.propagate_palette()
# ---------------------------------------------------------------------------


async def test_propagate_palette_reads_source_and_pushes_to_others(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path)
    # Simulate a palette hand-created through WLED's own /cpal.htm UI on c0,
    # after this session already connected.
    fake_wled._blobs["10.0.3.10"]["_palx_entries"][200] = [[0, 1, 2, 3], [255, 4, 5, 6]]
    install.c0.info["cpalcount"] = 1

    result = await install.propagate_palette("c0", 200, name="ember")

    assert (result["slot"], result["succeeded"]) == (0, ["c1"])
    assert install.c1.palettes.gradient(install.palettes.Ember).stops == [[0, 1, 2, 3], [255, 4, 5, 6]]
    # The source is recorded too, so the name works there as well.
    assert install.c0.palettes.id_of(install.palettes.Ember) == 200


async def test_propagate_palette_keeps_an_unnamed_palette_unnamed(fake_wled, tmp_path):
    install = await _installation(fake_wled, tmp_path, c0=_blob("10.0.3.10", 2))
    result = await install.propagate_palette("c0", 199)
    assert result["palette"] == install.palettes.Custom1
    assert install.c0.palettes.synced == {199} and install.c1.palettes.synced == {199}


async def test_propagate_palette_rejects_non_custom_source_id(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(ValueError, match="isn't a custom palette"):
        await install.propagate_palette("c0", 1)  # a built-in id in make_json_blob's default list


async def test_propagate_palette_unknown_source_ctrl_raises_keyerror(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(KeyError, match="c9"):
        await install.propagate_palette("c9", 195)


# ---------------------------------------------------------------------------
# Addressing a custom palette installation-wide: raise/warn with a fix
# ---------------------------------------------------------------------------

OTHER = [[0, 200, 0, 0], [255, 0, 0, 200]]


def _with_customs(ip: str, *stops: list, ver: str = "16.0.1") -> dict:
    """A controller holding these custom palettes, slot 0 first, unsynced."""
    blob = _blob(ip, ver=ver)
    base = 200 if ver.startswith("16") else 255
    blob["info"]["cpalcount"] = len(stops)
    blob["_palx_entries"] = {base - n: s for n, s in enumerate(stops)}
    return blob


async def _apply(install, steps: list[str]) -> None:
    """Run a fix's commands, as a user would paste them."""
    for step in steps:
        code = step.split("  #")[0].removeprefix("await ")
        await eval(code, {"inst": install})


def _fix_steps(message: str) -> list[str]:
    return [line.strip() for line in message.splitlines()[1:]]


def _assert_one_synced_gradient(install, value) -> None:
    [row] = install.palettes.report(value)
    assert (row.status, row.missing, row.clashes, row.fix) == ("synced", frozenset(), {}, [])


async def test_a_lacking_controller_raises_with_a_fix_that_works(fake_wled, tmp_path, capsys):
    install = await _installation(fake_wled, tmp_path)
    await install.push_palette(STOPS, "dusk", targets=["c0"])
    with pytest.raises(ValueError, match="Dusk isn't on c1") as e:
        install.pal(install.palettes.Dusk)
    steps = _fix_steps(str(e.value))
    assert steps == ['await inst.propagate_palette("c0", 200, targets=["c1"])']
    assert install.palettes.report(install.palettes.Dusk)[0].fix == steps

    await _apply(install, steps)
    install.pal(install.palettes.Dusk)
    _assert_one_synced_gradient(install, install.palettes.Dusk)


async def test_different_gradients_under_one_name_warn_and_the_fix_keeps_both(fake_wled, tmp_path, capsys):
    install = await _installation(
        fake_wled, tmp_path, _with_customs("10.0.3.10", STOPS), _with_customs("10.0.3.11", OTHER, ver="0.15.3")
    )
    with pytest.warns(RuntimeWarning, match="Custom0 is a different gradient on c1 than on c0") as w:
        install.pal(install.palettes.Custom0)
    assert install.c1.state.seg[0].pal == 255  # it still queues
    steps = _fix_steps(str(w[0].message))
    assert steps == [
        'await inst.push_palette(inst.c1.palettes.gradient(255).stops, "", slot=1)'
        "  # optional: keep c1's own, as Custom1 everywhere",
        'await inst.propagate_palette("c0", 200, targets=["c1"])',
    ]

    await _apply(install, steps)
    _assert_one_synced_gradient(install, install.palettes.Custom0)
    _assert_one_synced_gradient(install, install.palettes.Custom1)
    assert install.c0.palettes.gradient(install.palettes.Custom1).stops == OTHER


async def test_the_same_gradient_unsynced_warns_with_the_sync_command(fake_wled, tmp_path, capsys):
    install = await _installation(
        fake_wled, tmp_path, _with_customs("10.0.3.10", STOPS), _with_customs("10.0.3.11", STOPS)
    )
    with pytest.warns(RuntimeWarning, match="same gradient on c1 as on c0, but not synced") as w:
        install.pal(install.palettes.Custom0)
    steps = _fix_steps(str(w[0].message))
    assert steps == ['await inst.propagate_palette("c0", 200, targets=["c1"])']
    await _apply(install, steps)
    _assert_one_synced_gradient(install, install.palettes.Custom0)


async def test_a_synced_palette_in_the_way_moves_aside_keeping_its_name(fake_wled, tmp_path, capsys):
    install = await _installation(fake_wled, tmp_path)
    await install.push_palette(STOPS, "dusk", targets=["c0"])
    await install.push_palette(OTHER, "ember", targets=["c1"])
    with pytest.raises(ValueError, match="Dusk isn't on c1") as e:
        install.pal(install.palettes.Dusk)
    steps = _fix_steps(str(e.value))
    assert steps == [
        'await inst.push_palette(inst.c1.palettes.gradient(200).stops, "ember", targets=["c1"], slot=1)'
        "  # move c1's Ember out of slot 0",
        'await inst.propagate_palette("c0", 200, targets=["c1"])',
    ]

    await _apply(install, steps)
    _assert_one_synced_gradient(install, install.palettes.Dusk)
    assert install.c1.palettes.gradient(install.palettes.Ember).stops == OTHER


async def test_only_matched_controllers_count(fake_wled, tmp_path, capsys):
    """A selector matching only c0 (target map {0: ...}) neither raises
    nor warns about c1."""
    install = await _installation(
        fake_wled, tmp_path, _with_customs("10.0.3.10", STOPS), _with_customs("10.0.3.11", OTHER)
    )
    await install.push_palette(STOPS, "dusk", targets=["c0"], slot=1)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        install._check_palette(install.palettes.Dusk, {0: None})
        install._check_palette(install.palettes.Custom0, {0: None})
    with pytest.raises(ValueError, match="Dusk isn't on c1"):
        install._check_palette(install.palettes.Dusk, {0: None, 1: None})


async def test_builtins_and_ids_are_not_checked(fake_wled, tmp_path):
    install = await _installation(
        fake_wled, tmp_path, _with_customs("10.0.3.10", STOPS), _with_customs("10.0.3.11", OTHER)
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        install.pal(install.palettes.Lava)
        install.pal(200)
