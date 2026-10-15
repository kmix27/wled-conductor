import pytest

from wled_conductor.installation import Installation
from wled_conductor.named_colors import Colors
from wled_conductor.palette_builder import build_preview_strip

pytest.importorskip("ipywidgets")
pytest.importorskip("matplotlib")


FAKE_INSTALL = {
    "c0": {"ip": "10.0.4.10"},
    "c1": {"ip": "10.0.4.11"},
}


async def create_installation(cfg, tmp_path, **kwargs):
    """Installation.create(), always with an isolated synced-palette store
    (see test_palette_propagation.py's create_installation() for why)."""
    kwargs.setdefault("synced_palette_store_path", tmp_path / "synced_palettes.json")
    return await Installation.create(cfg, **kwargs)


# --- build_preview_strip() (pure, no widget) -----------------------------------

def test_preview_strip_matches_endpoints():
    strip = build_preview_strip([(0, Colors.BLACK), (255, Colors.WHITE)], width=4)
    assert tuple(strip[0, 0]) == (0, 0, 0)
    assert tuple(strip[0, 3]) == (255, 255, 255)


def test_preview_strip_propagates_invalid_input():
    with pytest.raises(ValueError):
        build_preview_strip([])


# --- PaletteBuilder widget -------------------------------------------------------

async def test_palette_builder_default_stops(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    pb = install.palette_builder()

    assert pb.current_stops() == [(0, Colors.BLACK), (255, Colors.WHITE)]


async def test_palette_builder_add_and_remove_row(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    pb = install.palette_builder()

    pb.add_button.click()
    assert len(pb._rows) == 3

    pb.remove_button.click()
    assert len(pb._rows) == 2


async def test_palette_builder_remove_keeps_at_least_one_row(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    pb = install.palette_builder(stops=[(0, Colors.BLACK)])

    pb.remove_button.click()

    assert len(pb._rows) == 1


async def test_palette_builder_push_writes_to_targets(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    pb = install.palette_builder(
        stops=[(0, Colors.BLACK), (255, Colors.RED)],
        name="test-gradient",
        targets=["c1"],
        slot=10,
    )

    pb.push_button.click()
    await pb._last_task

    assert install.c1.palettes.gradients[190].stops == [
        [0, *Colors.BLACK.value.tuple],
        [255, *Colors.RED.value.tuple],
    ]
    assert install._synced_palettes.is_synced(10)
    assert install.c1.palettes.id_of(install.palettes.TestGradient) == 190


async def test_palette_builder_push_reports_error_without_raising(fake_wled, tmp_path):
    install = await create_installation(FAKE_INSTALL, tmp_path)
    pb = install.palette_builder(targets=["not-a-controller"])

    pb.push_button.click()
    await pb._last_task  # must not raise -- errors are printed to pb.output

    assert install._synced_palettes.all_slots() == []
