import pytest

from wled_conductor.device import Device
from wled_conductor.installation import Installation
from conftest import make_json_blob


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


async def _blob_with_cpalcount(ip: str, cpalcount: int) -> dict:
    blob = make_json_blob(ip)
    blob["info"]["cpalcount"] = cpalcount
    return blob


async def test_push_palette_unknown_target_raises_keyerror(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(KeyError, match="c9"):
        await install.push_palette(STOPS, "sunset", targets=["c9"])


async def test_push_palette_empty_targets_raises_valueerror(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(ValueError, match="empty"):
        await install.push_palette(STOPS, "sunset", targets=[])


async def test_push_palette_auto_picks_lowest_simultaneously_free_id(fake_wled, tmp_path):
    fake_wled._blobs["10.0.3.10"] = await _blob_with_cpalcount("10.0.3.10", 2)  # next_free = 198
    fake_wled._blobs["10.0.3.11"] = await _blob_with_cpalcount("10.0.3.11", 5)  # next_free = 195
    install = await create_installation(FAKE_INSTALL, tmp_path)

    with pytest.warns(RuntimeWarning, match="gap"):
        result = await install.push_palette(STOPS, "sunset")

    assert result["sync_id"] == 195
    assert set(result["succeeded"]) == {"c0", "c1"}
    assert result["failed"] == {}


async def test_push_palette_explicit_sync_id_used_verbatim(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    result = await install.push_palette(STOPS, "sunset", sync_id=150)
    assert result["sync_id"] == 150


async def test_push_palette_refreshes_local_cache(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    result = await install.push_palette(STOPS, "sunset", sync_id=190, targets=["c0"])

    pal = install.c0.palettes._pal[190]
    assert pal._raw == STOPS
    assert result["succeeded"] == ["c0"]


async def test_push_palette_records_synced_store(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    await install.push_palette(STOPS, "sunset", sync_id=190)

    assert install._synced_palettes.is_synced(190)
    devices = install._synced_palettes.devices_for(190)
    assert {e["name"] for e in devices.values()} == {"sunset"}


async def test_push_palette_rejects_mixed_firmware_eras(fake_wled, tmp_path):
    blob_legacy = make_json_blob("10.0.3.11")
    blob_legacy["info"]["ver"] = "0.14.4"
    fake_wled._blobs["10.0.3.11"] = blob_legacy
    install = await create_installation(FAKE_INSTALL, tmp_path)

    with pytest.raises(ValueError, match="different custom-palette id layouts"):
        await install.push_palette(STOPS, "sunset")


async def test_push_palette_esp8266_cap_fails_only_that_device(fake_wled, tmp_path):
    # c1 is an ESP8266 already holding 9 of its 10 slots -- one more (any id
    # at or below its current floor) pushes it over the cap.
    blob_esp32 = await _blob_with_cpalcount("10.0.3.10", 2)  # next_free = 198
    blob_esp8266 = await _blob_with_cpalcount("10.0.3.11", 9)  # next_free = 191
    blob_esp8266["info"]["arch"] = "esp8266"
    fake_wled._blobs["10.0.3.10"] = blob_esp32
    fake_wled._blobs["10.0.3.11"] = blob_esp8266
    install = await create_installation(FAKE_INSTALL, tmp_path)

    # sync_id=191 (the shared min) needs 200-191+1=10 slots on c1 -- exactly
    # at its cap, so push explicit sync_id=190 instead to go one further
    # (11 needed, over the 10 cap) and confirm only c1 fails.
    result = await install.push_palette(STOPS, "sunset", sync_id=190)

    assert result["succeeded"] == ["c0"]
    assert "c1" in result["failed"]
    assert "esp8266" in result["failed"]["c1"].lower()


# ---------------------------------------------------------------------------
# Installation.propagate_palette()
# ---------------------------------------------------------------------------


async def test_propagate_palette_reads_source_and_pushes_to_others(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    # Simulate a palette hand-created through WLED's own /cpal.htm UI on c0,
    # after this session already connected.
    fake_wled._blobs["10.0.3.10"].setdefault("_palx_entries", {})[195] = [
        [0, 1, 2, 3],
        [255, 4, 5, 6],
    ]

    result = await install.propagate_palette("c0", 195)

    assert result["sync_id"] == 195
    assert result["succeeded"] == ["c1"]
    assert install.c1.palettes._pal[195]._raw == [[0, 1, 2, 3], [255, 4, 5, 6]]


async def test_propagate_palette_rejects_non_custom_source_id(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(ValueError, match="isn't a custom palette"):
        await install.propagate_palette("c0", 1)  # a built-in id in make_json_blob's default list


async def test_propagate_palette_unknown_source_ctrl_raises_keyerror(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    with pytest.raises(KeyError, match="c9"):
        await install.propagate_palette("c9", 195)
