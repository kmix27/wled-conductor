"""Palette values, gradients and catalogs: naming, the generated
built-ins, version-aware custom/usermod classification, lookups, the
installation-wide merge, color-strip previews, and
build_distance_data()'s nearest-neighbor (not full pairwise) output.
"""

import importlib.util
import sys
import warnings
from pathlib import Path

import pytest

from wled_conductor.models import _classify_mutable_palette_ids, _is_v16_plus, _parse_wled_version
from wled_conductor.palette_defs import BUILTIN_PALETTES, Palettes
from wled_conductor.palettes import Palette, PaletteCatalog, PaletteGradient, _palette_key

ROOT = Path(__file__).resolve().parent.parent

CUSTOM_A = [[0, 255, 0, 0], [128, 0, 255, 0], [255, 0, 0, 255]]
CUSTOM_B = [[0, 0, 255, 0], [255, 255, 0, 0]]
NAMES_16 = [p.name for p in BUILTIN_PALETTES]
NAMES_15 = NAMES_16[:-1]
V16 = {"ver": "16.0.1", "cpalcount": 2, "umpalcount": 1}


def _generator():
    spec = importlib.util.spec_from_file_location("gen_palette_defs", ROOT / "scripts" / "gen_palette_defs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GEN = _generator()


def value(key: str, kind: str = "custom", name: str = "") -> Palette:
    return Palette(name, key, kind)


def gradient(pid: int, data, key: str = "") -> PaletteGradient:
    return PaletteGradient(pid, value(key or f"P{pid}"), data)


# --- naming ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,key",
    [
        ("Red & Blue", "RedAndBlue"),
        ("* Colors 1&2", "Colors1And2"),
        ("* Random Cycle", "RandomCycle"),
        ("C9 2", "C9_2"),
        ("C9 New", "C9New"),
        ("Hult 64", "Hult64"),
        ("Candy2", "Candy2"),
        ("orangePurpleGreen bands", "OrangePurpleGreenBands"),
        ("dusk", "Dusk"),
        ("2 tone", "Pal2Tone"),
        ("&", "And"),
        ("***", None),
    ],
)
def test_palette_keys(name, key):
    assert _palette_key(name) == key


# --- the generated built-ins ----------------------------------------------------------


def test_palette_defs_is_up_to_date():
    releases = GEN.load_releases()
    source = GEN.render(GEN.build(releases), list(releases))
    assert (ROOT / "src" / "wled_conductor" / "palette_defs.py").read_text() == source, (
        "run scripts/gen_palette_defs.py"
    )


def test_generated_palettes_are_in_id_order_with_release_ranges():
    assert len(BUILTIN_PALETTES) == 72
    assert BUILTIN_PALETTES[8] == Palette("Lava", "Lava", "builtin")
    assert all(p.kind == "state_defined" for p in BUILTIN_PALETTES[:6])
    assert all(p.kind == "builtin" for p in BUILTIN_PALETTES[6:])
    assert BUILTIN_PALETTES[71].key == "TrafficLight" and BUILTIN_PALETTES[71].since == "16.0.0"
    assert {p.since for p in BUILTIN_PALETTES[:71]} == {"0.14.0"}


def test_every_generated_palette_is_declared_on_palettes():
    declared = Palettes.__annotations__
    assert list(declared) == [p.key for p in BUILTIN_PALETTES]


def test_generator_refuses_a_release_that_moves_a_palette():
    releases = {"0.14.0": ["Default", "Party"], "0.15.0": ["Default", "Cloud", "Party"]}
    with pytest.raises(SystemExit, match="palette 1 is 'Cloud', was 'Party'"):
        GEN.build(releases)


def test_generator_records_when_a_palette_was_added():
    records = GEN.build({"0.14.0": ["Default"], "16.0.0": ["Default", "Traffic Light"]})
    assert [(r["key"], r["since"]) for r in records] == [("Default", "0.14.0"), ("TrafficLight", "16.0.0")]


# --- values ---------------------------------------------------------------------------


def test_values_are_equal_by_palette_whatever_made_them():
    generated = BUILTIN_PALETTES[8]
    runtime = Palette("Lava", "Lava", "builtin")
    assert generated == runtime and hash(generated) == hash(runtime)
    assert Palette("", "Custom0", "custom") != Palette("", "Custom0", "usermod")
    assert repr(generated) == "<Palette Lava (builtin)>"


def test_values_are_immutable():
    with pytest.raises(AttributeError):
        BUILTIN_PALETTES[8].key = "Fire"


# --- gradients ------------------------------------------------------------------------


def test_gradient_defaults_are_not_shared():
    a, b = PaletteGradient(72, value("A")), PaletteGradient(73, value("B"))
    assert a.stops is not b.stops
    assert a._colors is not b._colors
    assert a.n_colors == 0


def test_gradient_colors_parsed_once():
    g = gradient(200, CUSTOM_A)
    assert g.cstart is g.cstart is g._colors[0]
    assert g.cend is g._colors[-1]
    assert (g.c0, g.c1, g.c2) == tuple(g._colors)


def test_gradient_lab_colors_and_mean_lum():
    g = gradient(200, CUSTOM_A)
    labs = g.lab_colors()
    assert len(labs) == len(CUSTOM_A)
    assert g.mean_lab_lum() == pytest.approx(sum(lab[0] for lab in labs) / len(labs))


def test_gradient_names_come_from_its_value():
    g = PaletteGradient(8, BUILTIN_PALETTES[8], CUSTOM_A)
    assert (g.name, g.ptype, g.palette) == ("Lava", "builtin", BUILTIN_PALETTES[8])
    assert "Lava" in repr(g)


def test_distance_is_symmetric_across_orientations():
    """a.distance(b)'s 4 values are b.distance(a)'s, with the orientation
    labels read the other way, which is why build_distance_data() runs
    both directions."""
    a, b = gradient(200, CUSTOM_A, "A"), gradient(199, CUSTOM_B, "B")
    d_ab = {v["d"] for v in a.distance(b).values()}
    d_ba = {v["d"] for v in b.distance(a).values()}
    assert sorted(d_ab) == pytest.approx(sorted(d_ba))


def test_distance_zero_between_identical_gradients():
    a, b = gradient(200, CUSTOM_A, "A"), gradient(199, CUSTOM_A, "Copy")
    best = min(a.distance(b).values(), key=lambda o: o["d"])
    assert best["d"] == pytest.approx(0.0, abs=1e-6)


def test_distance_commands_use_palette_values():
    a, b = gradient(200, CUSTOM_A, "A"), gradient(199, CUSTOM_B, "B")
    assert a.distance(b)["rev_b"]["command"] == (
        ".seg(seg_tags=[], seg_kwd='', pal=inst.palettes.A, rev=False)"
        ".seg(seg_tags=[], seg_kwd='', pal=inst.palettes.B, rev=True).sync()"
    )


# --- previews -------------------------------------------------------------------------


def test_gradient_show_returns_a_css_gradient_strip():
    pytest.importorskip("IPython")
    g = PaletteGradient(8, BUILTIN_PALETTES[8], CUSTOM_A)
    html = g.show().data
    assert "linear-gradient(to right, rgb(255,0,0) 0.0%, rgb(0,255,0) 50.2%, rgb(0,0,255) 100.0%)" in html
    assert "8 Lava" in html


def test_gradient_show_labels_by_identifier():
    pytest.importorskip("IPython")
    assert "200 Custom0" in gradient(200, CUSTOM_A, "Custom0").show().data
    named = PaletteGradient(200, Palette("yel org bands", "YelOrgBands", "custom"), CUSTOM_A)
    assert "200 YelOrgBands" in named.show().data


def test_gradient_show_handles_a_single_stop():
    pytest.importorskip("IPython")
    html = gradient(200, [[0, 10, 20, 30]]).show().data
    assert "rgb(10,20,30) 0.0%, rgb(10,20,30) 0.0%" in html


def test_gradient_show_falls_back_to_ansi_without_ipython(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "IPython.display", None)
    assert gradient(200, CUSTOM_B, "B").show() is None
    out = capsys.readouterr().out
    # Ends at the last stop's color, blended in between.
    assert out.startswith("\033[48;2;0;255;0m ")
    assert "\033[48;2;255;0;0m \033[0m 200 B" in out
    assert out.count("\033[48;2;") == 48


LAVA_STOPS = [[0, 0, 0, 0], [255, 255, 0, 0]]
CUSTOM_C = [[0, 9, 9, 9], [255, 1, 1, 1]]


def fleet(**overrides):
    """p0 and p2 on 16.0.1, p1 on 0.15.3 (custom ids count down from 255).

    Slot 0 is synced as "yel org bands" on p0 and p1 and holds the same
    gradient, unsynced, on p2. Slot 1 is unsynced on p0 and p1, with
    different gradients.
    """
    spec = {
        "p0": (NAMES_16, {8: LAVA_STOPS, 71: LAVA_STOPS, 200: CUSTOM_A, 199: CUSTOM_B},
               {"ver": "16.0.1", "cpalcount": 2}, {0: "yel org bands"}),
        "p1": (NAMES_15, {8: LAVA_STOPS, 255: CUSTOM_A, 254: CUSTOM_C},
               {"ver": "0.15.3", "cpalcount": 2}, {0: "yel org bands"}),
        "p2": (NAMES_16, {8: LAVA_STOPS, 71: LAVA_STOPS, 200: CUSTOM_A},
               {"ver": "16.0.1", "cpalcount": 1}, {}),
    }
    spec.update(overrides)
    catalogs = {
        name: Palettes.from_device(names, data, info=info, synced_names=synced, label=name)
        for name, (names, data, info, synced) in spec.items()
    }
    return catalogs, Palettes.merged(lambda: catalogs)


def test_report_gives_a_builtin_on_every_controller_one_row():
    _, pals = fleet()
    [lava] = pals.report(pals.Lava)
    assert (lava.keys, lava.ids) == ({c: "Lava" for c in ("p0", "p1", "p2")}, {c: 8 for c in ("p0", "p1", "p2")})
    assert (lava.status, lava.missing, lava.ui_names, lava.clashes) == ("synced", frozenset(), {}, {})


def test_report_marks_a_builtin_some_firmware_lacks_partial():
    _, pals = fleet()
    [light] = pals.report("TrafficLight")
    assert (light.status, light.on, light.missing) == ("partial", {"p0", "p2"}, {"p1"})


def test_report_joins_one_gradient_across_names_ids_and_sync_state():
    """p2 holds the synced palette's gradient unsynced, as Custom0."""
    _, pals = fleet()
    [row] = pals.report(pals.YelOrgBands)
    assert row.keys == {"p0": "YelOrgBands", "p1": "YelOrgBands", "p2": "Custom0"}
    assert row.ids == {"p0": 200, "p1": 255, "p2": 200}
    assert (row.status, row.synced_on, row.missing) == ("partial", {"p0", "p1"}, frozenset())
    assert row.ui_names == {c: "~ Custom 0 ~" for c in ("p0", "p1", "p2")}


def test_report_gives_different_gradients_under_one_name_a_row_each():
    _, pals = fleet()
    rows = pals.report("Custom1")
    assert [(r.ids, r.status, r.missing, r.clashes) for r in rows] == [
        ({"p0": 199}, "unsynced", {"p1", "p2"}, {"Custom1": {"p1"}}),
        ({"p1": 254}, "unsynced", {"p0", "p2"}, {"Custom1": {"p0"}}),
    ]
    assert all(r.ui_names == {} for r in rows)


def test_report_marks_a_palette_synced_everywhere_synced():
    _, pals = fleet(p2=(NAMES_16, {8: LAVA_STOPS, 200: CUSTOM_A}, {"ver": "16.0.1", "cpalcount": 1},
                        {0: "yel org bands"}))
    [row] = pals.report(pals.YelOrgBands)
    assert (row.status, row.synced_on, row.keys["p2"]) == ("synced", {"p0", "p1", "p2"}, "YelOrgBands")


def test_report_splits_a_synced_palette_edited_on_one_controller():
    _, pals = fleet(p1=(NAMES_15, {8: LAVA_STOPS, 255: CUSTOM_C}, {"ver": "0.15.3", "cpalcount": 1},
                        {0: "yel org bands"}))
    rows = pals.report(pals.YelOrgBands)
    assert [(r.on, r.synced_on, r.status, r.clashes) for r in rows] == [
        ({"p0", "p2"}, {"p0"}, "partial", {"YelOrgBands": {"p1"}}),
        ({"p1"}, {"p1"}, "partial", {"YelOrgBands": {"p0"}}),
    ]


def test_report_splits_a_builtin_whose_stops_differ_by_firmware():
    _, pals = fleet(p1=(NAMES_15, {8: CUSTOM_C}, {"ver": "0.15.3", "cpalcount": 0}, {}))
    rows = pals.report(pals.Lava)
    assert [(r.on, r.status, r.clashes) for r in rows] == [
        ({"p0", "p2"}, "partial", {"Lava": {"p1"}}),
        ({"p1"}, "partial", {"Lava": {"p0", "p2"}}),
    ]


def test_report_names_each_clashing_identifier_and_where():
    """p0's synced YelOrgBands is Custom0 by hand on p2; p1's
    YelOrgBands was edited, and p3's own Custom0 is something else."""
    def device(label, stops, synced):
        return Palettes.from_device(NAMES_16, {200: stops}, info={"ver": "16.0.1", "cpalcount": 1},
                                    synced_names={0: "yel org bands"} if synced else {}, label=label)

    catalogs = {
        "p0": device("p0", CUSTOM_A, True),
        "p1": device("p1", CUSTOM_B, True),
        "p2": device("p2", CUSTOM_A, False),
        "p3": device("p3", CUSTOM_C, False),
    }
    pals = Palettes.merged(lambda: catalogs)
    [row] = [r for r in pals.report() if "p0" in r.on]
    assert row.keys == {"p0": "YelOrgBands", "p2": "Custom0"}
    assert row.clashes == {"Custom0": {"p3"}, "YelOrgBands": {"p1"}}
    pytest.importorskip("IPython")
    assert "Custom0 differs on p3<br>YelOrgBands differs on p1" in pals.show().data


def test_report_gives_a_gradient_held_twice_a_row_per_copy():
    cat = PaletteCatalog.from_device(["Default"], {200: CUSTOM_A, 199: CUSTOM_A}, info={"ver": "16.0.1", "cpalcount": 2})
    assert [r.ids for r in cat.report()] == [{"?": 200}, {"?": 199}]


def test_report_orders_builtins_then_customs_by_slot():
    _, pals = fleet()
    assert [r.ids.get("p0", r.ids.get("p1")) for r in pals.report()] == [8, 71, 200, 199, 254]


def test_report_filters_by_kind_and_status():
    _, pals = fleet()
    assert [r.kind for r in pals.report(kind="custom")] == ["custom"] * 3
    assert [r.status for r in pals.report(kind="custom", status="partial")] == ["partial"]
    assert [r.keys for r in pals.report(status="synced")] == [{c: "Lava" for c in ("p0", "p1", "p2")}]
    with pytest.raises(ValueError, match="kind must be one of"):
        pals.report(kind="built-in")
    with pytest.raises(ValueError, match="status must be one of"):
        pals.report(status="drifted")


def test_report_takes_palettes_in_the_order_given():
    catalogs, pals = fleet()
    assert [r.kind for r in pals.report("YelOrgBands", "Lava")] == ["custom", "builtin"]
    assert [r.ids for r in catalogs["p0"].report(199, "Lava")] == [{"p0": 199}, {"p0": 8}]
    with pytest.raises(ValueError, match="no gradient stops"):
        catalogs["p0"].report(3)
    with pytest.raises(ValueError, match="NoSuchPalette"):
        pals.report("NoSuchPalette")


def test_device_report_covers_that_controller_alone():
    catalogs, _ = fleet()
    rows = {r.ids["p0"]: r for r in catalogs["p0"].report(kind="custom")}
    assert (rows[200].status, rows[200].missing, rows[200].clashes) == ("synced", frozenset(), {})
    assert rows[199].status == "unsynced"


def test_installation_show_merges_cells_controllers_agree_on():
    pytest.importorskip("IPython")
    _, pals = fleet()
    table = pals.show(kind="custom").data
    assert "p0, p2: 200<br>p1: 255" in table
    assert "p0, p1: YelOrgBands<br>p2: Custom0" in table
    assert "partial (synced on p0, p1)" in table
    assert "~ Custom 0 ~" in table
    assert ">missing<" in table and ">p1, p2<" in table
    assert "Custom1 differs on p1" in table and "Custom1 differs on p0" in table


def test_device_show_drops_installation_columns():
    pytest.importorskip("IPython")
    catalogs, _ = fleet()
    table = catalogs["p0"].show().data
    assert ">YelOrgBands<" in table and ">~ Custom 0 ~<" in table
    assert ">on<" not in table and ">missing<" not in table and ">note<" not in table


def test_show_falls_back_to_ansi_text_without_ipython(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "IPython.display", None)
    _, pals = fleet()
    assert pals.show(pals.Lava) is None
    head, row = capsys.readouterr().out.splitlines()
    assert head.split() == ["id", "name", "kind", "status", "on"]
    assert row.count("\033[48;2;") == 24
    assert row.rsplit("\033[0m", 1)[1].split() == ["8", "Lava", "builtin", "synced", "all"]


def test_show_text_centers_the_strip_and_single_values_on_mapped_rows(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "IPython.display", None)
    _, pals = fleet()
    pals.show(pals.YelOrgBands)
    head, first, second = capsys.readouterr().out.splitlines()
    # Two lines tall: the strip and single values sit on the first.
    assert first.count("\033[48;2;") == 24 and "\033[" not in second
    assert first.rsplit("\033[0m", 1)[1].split()[:4] == ["p0,", "p2:", "200", "p0,"]
    assert "custom" in first and "custom" not in second
    assert second.split() == ["p1:", "255", "p2:", "Custom0"]


def test_show_with_no_rows_says_so():
    pytest.importorskip("IPython")
    _, pals = fleet()
    assert "(no palettes)" in pals.show(kind="usermod").data

# --- a device's catalog ---------------------------------------------------------------


def test_device_catalog_with_no_palettes():
    cat = PaletteCatalog.from_device([], {})
    assert list(cat) == [] and cat.gradients == {} and cat.distance_data == {}


def test_device_catalog_uses_generated_values_for_builtins():
    cat = Palettes.from_device(NAMES_16, {8: CUSTOM_A}, info=V16)
    assert cat.Lava is BUILTIN_PALETTES[8]
    assert cat.Default.kind == "state_defined"
    assert cat.id_of(cat.TrafficLight) == 71
    assert list(cat.gradients) == [8]


def test_builtins_need_no_gradient_data():
    """The fast path never re-fetches ids 0-5, and values come from the
    names list, not palx."""
    cat = PaletteCatalog.from_device(NAMES_16, {})
    assert cat.id_of(BUILTIN_PALETTES[3]) == 3
    with pytest.raises(ValueError, match="no gradient stops"):
        cat.gradient(3)


def test_v16_customs_count_down_from_200_and_usermods_from_255():
    cat = PaletteCatalog.from_device(NAMES_16, {200: CUSTOM_A, 199: CUSTOM_B, 255: CUSTOM_A}, info=V16)
    assert cat[200] == value("Custom0") and cat[199] == value("Custom1")
    assert cat[255] == value("Usermod255", "usermod")
    assert cat.gradient(cat.Custom1).stops == CUSTOM_B


def test_pre_v16_customs_count_down_from_255():
    info = {"ver": "0.15.3", "cpalcount": 2, "umpalcount": 0}
    cat = PaletteCatalog.from_device(NAMES_15, {255: CUSTOM_A, 254: CUSTOM_B}, info=info)
    assert cat[255] == value("Custom0") and cat[254] == value("Custom1")


def test_the_same_slot_is_one_value_on_either_side_of_16():
    old = PaletteCatalog.from_device(NAMES_15, {255: CUSTOM_A}, info={"ver": "0.15.3", "cpalcount": 1})
    new = PaletteCatalog.from_device(NAMES_16, {200: CUSTOM_A}, info={"ver": "16.0.1", "cpalcount": 1})
    assert old[255] == new[200]
    assert (old.id_of(new[200]), new.id_of(old[255])) == (255, 200)


def test_without_info_ids_are_classified_by_range():
    cat = PaletteCatalog.from_device(["Default"], {200: CUSTOM_A, 201: CUSTOM_B})
    assert cat[200] == value("Custom0")
    assert cat[201] == value("Usermod201", "usermod")


def test_synced_customs_take_their_names():
    data = {200: CUSTOM_A, 199: CUSTOM_B, 198: CUSTOM_A}
    info = {"ver": "16.0.1", "cpalcount": 3}
    cat = PaletteCatalog.from_device(NAMES_16, data, info=info, synced_names={0: "dusk", 1: ""})
    assert cat.Dusk == Palette("dusk", "Dusk", "custom")
    assert cat["dusk"] is cat.Dusk
    assert cat.Custom1.name == "" and cat.Custom2.name == ""
    assert "Custom0" not in cat
    assert cat.synced == {200, 199}
    assert (cat._identity(200), cat._identity(199), cat._identity(198)) == ("Dusk", "Custom1", None)


def test_customs_list_in_slot_order_after_builtins():
    data = {198: CUSTOM_A, 200: CUSTOM_A, 199: CUSTOM_B, 255: CUSTOM_A}
    cat = PaletteCatalog.from_device(["Default"], data, info={"ver": "16.0.1", "cpalcount": 3, "umpalcount": 1})
    assert [p.key for p in cat] == ["Default", "Custom0", "Custom1", "Custom2", "Usermod255"]


def test_builtin_ids_with_info_do_not_warn():
    """Only an id outside both the names list and the firmware's custom/
    usermod counts warns."""
    data = {i: CUSTOM_A for i in range(6, 72)}
    data[200] = CUSTOM_B
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cat = PaletteCatalog.from_device(NAMES_16, data, info={"ver": "16.0.1", "cpalcount": 1})
    assert all(cat[i].kind == "builtin" for i in range(6, 72))


def test_unpredicted_id_warns_and_falls_back_to_range_guess():
    with pytest.warns(RuntimeWarning, match="wasn't predicted"):
        cat = PaletteCatalog.from_device([], {200: CUSTOM_A}, info={"ver": "16.0.1", "cpalcount": 0})
    assert cat[200] == value("Custom0")


def test_identifier_collision_warns_and_keeps_the_first():
    names = NAMES_16[:6] + ["Fire", "fire!"]
    with pytest.warns(RuntimeWarning, match="both named 'Fire'"):
        cat = PaletteCatalog.from_device(names, {6: CUSTOM_A, 7: CUSTOM_B})
    assert cat.id_of(cat.Fire) == 6
    assert cat[7].key == "Fire" and cat.gradient(7).stops == CUSTOM_B


def test_unknown_builtin_names_get_runtime_values():
    names = NAMES_16 + ["Neon Dream"]
    cat = PaletteCatalog.from_device(names, {})
    assert cat.NeonDream == Palette("Neon Dream", "NeonDream", "builtin")
    assert cat.id_of("Neon Dream") == 72


def test_lookups_by_attribute_name_identifier_and_id():
    cat = Palettes.from_device(NAMES_16, {})
    assert cat["Red & Blue"] is cat["RedAndBlue"] is cat.RedAndBlue is cat[16]
    assert "Lava" in cat and cat.Lava in cat and 71 in cat
    assert "RedAndBlue" in dir(cat)
    assert len(cat) == 72


def test_missing_palettes_explain_themselves():
    cat = PaletteCatalog.from_device(NAMES_15, {}, info={"ver": "0.15.3"}, label="t1")
    with pytest.raises(AttributeError, match=r"t1 \(WLED 0.15.3\) doesn't report TrafficLight \(WLED 16.0.0\+\)"):
        cat.TrafficLight
    with pytest.raises(ValueError, match="doesn't report TrafficLight"):
        cat.id_of(BUILTIN_PALETTES[71])
    with pytest.raises(KeyError, match="did you mean Lava"):
        cat["Lavaa"]
    with pytest.raises(ValueError, match="has no palette 'Dusk'"):
        cat.id_of(value("Dusk"))
    with pytest.raises(KeyError, match="no palette id 200"):
        cat[200]


def test_id_of_checks_the_kind_not_just_the_identifier():
    cat = PaletteCatalog.from_device(["Default"], {200: CUSTOM_A}, info={"ver": "16.0.1", "cpalcount": 1})
    with pytest.raises(ValueError):
        cat.id_of(value("Custom0", "usermod"))


# --- the installation's merged catalog ------------------------------------------------


def test_merged_catalog_offers_every_controllers_palettes():
    t0 = Palettes.from_device(NAMES_16, {200: CUSTOM_A}, info={"ver": "16.0.1", "cpalcount": 1})
    t1 = Palettes.from_device(NAMES_15, {}, info={"ver": "0.15.3"})
    inst = Palettes.merged(lambda: {"t0": t0, "t1": t1})
    assert inst.TrafficLight == BUILTIN_PALETTES[71]
    assert inst.Custom0 == value("Custom0")
    assert [p.kind for p in inst][-1] == "custom"
    assert len(inst) == 73
    with pytest.raises(TypeError, match="differ between controllers"):
        inst[200]
    with pytest.raises(TypeError, match="resolves per controller"):
        inst.id_of(inst.Lava)
    with pytest.raises(AttributeError, match="no controller reports TrafficLight"):
        Palettes.merged(lambda: {"t1": t1}).TrafficLight


def test_merged_catalog_follows_a_controllers_new_catalog():
    catalogs = {"t0": Palettes.from_device(NAMES_16, {})}
    inst = Palettes.merged(lambda: catalogs)
    assert "Custom0" not in inst
    catalogs["t0"] = Palettes.from_device(NAMES_16, {200: CUSTOM_A}, info={"ver": "16.0.1", "cpalcount": 1})
    assert inst.Custom0 == value("Custom0")


def test_merged_catalog_skips_controllers_without_palettes():
    inst = Palettes.merged(lambda: {"t0": None, "t1": Palettes.from_device(NAMES_16, {})})
    assert inst.Lava == BUILTIN_PALETTES[8]


# --- build_distance_data() / nearest() ------------------------------------------------


def _catalog(n: int) -> PaletteCatalog:
    data = {
        200 - i: [[0, (i * 37) % 255, 0, 0], [255, (i * 53 + 40) % 255, 0, 255]]
        for i in range(n)
    }
    return PaletteCatalog.from_device([], data)


def _count_distance_calls(monkeypatch):
    calls = {"n": 0}
    original = PaletteGradient.distance

    def counting(self, other):
        calls["n"] += 1
        return original(self, other)

    monkeypatch.setattr(PaletteGradient, "distance", counting)
    return calls


def test_build_distance_data_calls_distance_once_per_direction(monkeypatch):
    """Both directions of every pair (n*(n-1)), no more: orientation
    labels differ by direction."""
    cat = _catalog(6)
    calls = _count_distance_calls(monkeypatch)
    cat.build_distance_data()
    n = len(cat.gradients)
    assert calls["n"] == n * (n - 1)


def test_neighbors_are_labeled_from_their_own_palettes_perspective():
    """A neighbor entry filed under P reads as P (or P reversed) merging
    into the neighbor, not the other way round."""
    cat = _catalog(5)
    cat.build_distance_data()
    for g in cat.gradients.values():
        for entry in cat.distance_data[g.name]:
            assert entry["name"] == cat.gradients[entry["id"]].name
            assert entry["description"].split("->")[0] in (g.name, f"rev({g.name})")
        assert g.neighbors == cat.distance_data[g.name]


def test_build_distance_data_caps_and_sorts_neighbors():
    cat = _catalog(8)
    assert cat.build_distance_data(top_n=3) is None
    for neighbors in cat.distance_data.values():
        assert len(neighbors) <= 3
        assert [e["d"] for e in neighbors] == sorted(e["d"] for e in neighbors)


def test_build_distance_data_default_top_n_is_10():
    cat = _catalog(15)
    cat.build_distance_data()
    assert all(len(n) <= 10 for n in cat.distance_data.values())


def test_nearest_reads_the_last_build_by_value_or_name():
    cat = _catalog(5)
    cat.build_distance_data(top_n=5)
    assert cat.nearest(cat.Custom0, n=1) == cat.nearest("Custom0")[:1]
    assert cat.nearest("NoSuchPalette") == []


def test_distance_data_is_empty_before_a_build():
    cat = _catalog(3)
    assert cat.distance_data == {} and cat.distance_data_by_id == {}
    assert cat.nearest("Custom0") == []


def test_distance_data_by_id_is_untrimmed():
    """A PaletteIndexStore cache built at one top_n must stay valid at
    another, so the id-keyed data keeps every neighbor."""
    cat = _catalog(6)
    cat.build_distance_data(top_n=2)
    assert all(len(entries) == 5 for entries in cat.distance_data_by_id.values())


def test_cached_bb_skips_pairs_where_both_ids_are_cached(monkeypatch):
    cat = _catalog(6)
    cat.build_distance_data()
    bb_ids = list(cat.gradients)[:4]
    cached_bb = {pid: cat.distance_data_by_id[pid] for pid in bb_ids}

    calls = _count_distance_calls(monkeypatch)
    _catalog(6).build_distance_data(cached_bb=cached_bb)
    n, bb = 6, len(bb_ids)
    assert calls["n"] == n * (n - 1) - bb * (bb - 1)


def test_cached_bb_labels_are_derived_not_read_from_the_cache():
    """The cache's data is ids, distances and orientation; names and
    commands come from the catalog, so they can't go stale."""
    full = _catalog(4)
    full.build_distance_data()
    stale = {
        pid: [{**e, "name": "old_name", "description": "old", "command": "old"} for e in entries]
        for pid, entries in full.distance_data_by_id.items()
    }
    cached = _catalog(4)
    cached.build_distance_data(cached_bb=stale)
    assert cached.distance_data == full.distance_data


def test_cached_bb_entries_match_a_fresh_computation():
    full = _catalog(6)
    full.build_distance_data()
    bb_ids = list(full.gradients)[:4]
    cached = _catalog(6)
    cached.build_distance_data(cached_bb={pid: full.distance_data_by_id[pid] for pid in bb_ids})
    for pid in bb_ids:
        got = {(e["id"], e["d"]) for e in cached.distance_data_by_id[pid]}
        assert got == {(e["id"], e["d"]) for e in full.distance_data_by_id[pid]}


# --- firmware-version palette id classification ---------------------------------------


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
    [(None, True), ((16, 0, 0), True), ((16, 0, 1), True), ((17, 0, 0), True), ((15, 0, 0), False), ((0, 14, 0), False)],
)
def test_is_v16_plus(version, expected):
    assert _is_v16_plus(version) is expected


def test_classify_mutable_palette_ids_v16_plus_has_separate_usermod_range():
    ids = _classify_mutable_palette_ids(cpalcount=2, umpalcount=1, version=(16, 0, 1))
    assert ids == {200: "custom", 199: "custom", 255: "usermod"}


def test_classify_mutable_palette_ids_pre_v16_counts_down_from_255():
    ids = _classify_mutable_palette_ids(cpalcount=3, umpalcount=5, version=(14, 0, 0))
    assert ids == {255: "custom", 254: "custom", 253: "custom"}


def test_classify_mutable_palette_ids_pre_v16_ignores_umpalcount():
    assert _classify_mutable_palette_ids(cpalcount=0, umpalcount=10, version=(15, 0, 0)) == {}


def test_classify_mutable_palette_ids_usermod_capped_at_55():
    ids = _classify_mutable_palette_ids(cpalcount=0, umpalcount=999, version=(16, 0, 0))
    assert {pid for pid, t in ids.items() if t == "usermod"} == set(range(201, 256))


def test_classify_mutable_palette_ids_unknown_version_defaults_to_v16_layout():
    ids = _classify_mutable_palette_ids(cpalcount=1, umpalcount=1, version=None)
    assert ids == {200: "custom", 255: "usermod"}


# --- fixes ----------------------------------------------------------------------------

GRAY = [[i * 17, 128, 128, 128] for i in range(16)]


def test_fix_never_converges_on_a_gray_gap_filler():
    _, pals = fleet(
        p0=(NAMES_16, {200: GRAY}, {"ver": "16.0.1", "cpalcount": 1}, {}),
        p1=(NAMES_15, {255: CUSTOM_C}, {"ver": "0.15.3", "cpalcount": 1}, {}),
        p2=(NAMES_16, {200: GRAY}, {"ver": "16.0.1", "cpalcount": 1}, {}),
    )
    rows = {r.on: r for r in pals.report(kind="custom")}
    assert rows[frozenset({"p1"})].fix == ['await inst.propagate_palette("p1", 255, targets=["p0", "p2"])']
    assert rows[frozenset({"p0", "p2"})].fix == []


def test_fix_is_none_when_only_gray_gap_fillers_hold_it():
    _, pals = fleet(
        p0=(NAMES_16, {200: GRAY}, {"ver": "16.0.1", "cpalcount": 1}, {}),
        p1=(NAMES_15, {}, {"ver": "0.15.3", "cpalcount": 0}, {}),
        p2=(NAMES_16, {}, {"ver": "16.0.1", "cpalcount": 0}, {}),
    )
    assert [r.fix for r in pals.report(kind="custom")] == [[]]


def test_fix_shows_on_the_row_it_copies():
    _, pals = fleet()
    rows = pals.report(kind="custom")
    assert [r.fix for r in rows] == [
        ['await inst.propagate_palette("p0", 200, targets=["p2"])'],
        [
            'await inst.push_palette(inst.p1.palettes.gradient(254).stops, "", slot=2)'
            "  # optional: keep p1's own, as Custom2 everywhere",
            'await inst.propagate_palette("p0", 199, targets=["p1", "p2"])',
        ],
        [],
    ]
