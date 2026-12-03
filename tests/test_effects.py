"""Effect classes: naming, values, per-controller resolution, merging.

Controllers here report real effect metadata, taken from the release
sources `scripts/gen_effect_defs.py` generates `effect_defs` from.
"""

import dataclasses
import importlib.util
import inspect
from pathlib import Path

import pytest

from conftest import make_json_blob
from wled_conductor import effect_defs
from wled_conductor.effect_defs import EFFECTS, Effects
from wled_conductor.effects import Effect, _class_name, _param_name
from wled_conductor.installation import Installation
from wled_conductor.models import Segment
from wled_conductor.parse_effect_metadata import parse_effects

ROOT = Path(__file__).resolve().parent.parent


def _generator():
    spec = importlib.util.spec_from_file_location("gen_effect_defs", ROOT / "scripts" / "gen_effect_defs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GEN = _generator()
RELEASES = GEN.load_releases()


def release(version: str, names: list[str]) -> tuple[list[str], list[str]]:
    """Return `(effect names, fxdata)` as a controller on `version` reports them."""
    by_name = dict(s.partition("@")[::2] for s in RELEASES[version].values())
    return names, [by_name.get(n, "") for n in names]


def catalog(version="16.0.1", names=None, label="c0") -> Effects:
    names = names or ["Solid", "Blink", "Rainbow", "Scan", "Aurora", "Sparkle+", "Scanner", "RSVD", "RSVD"]
    effect_names, fxdata = release(version, names)
    return Effects.from_metadata(parse_effects(effect_names, fxdata), label, version)


# --- naming --------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, ident",
    [
        ("Rainbow", "Rainbow"),
        ("Fireworks 1D", "Fireworks1D"),
        ("Sparkle+", "SparklePlus"),
        ("TV Simulator", "TVSimulator"),
        ("PS 1D Balance", "PS1DBalance"),
        ("1D Thing", "Fx1DThing"),
        ("-", None),
    ],
)
def test_class_names(name, ident):
    assert _class_name(name) == ident


@pytest.mark.parametrize(
    "label, slot, ident",
    [
        ("Effect speed", "sx", "speed"),
        ("Custom 3", "c3", "custom3"),
        ("Option 1", "o1", "option1"),
        ("Duty cycle", "ix", "duty_cycle"),
        ("# of dots", "ix", "num_dots"),
        ("Max # of ripples", "ix", "max_num_ripples"),
        ("% of fill", "ix", "pct_fill"),
        ("Speed(+/-)", "c1", "speed"),
        ("Time [min]", "sx", "time_min"),
        ("2D Blur", "c2", "blur_2d"),
        ("Colors", "c1", "colors_"),
        ("Since", "c1", "since_"),
        ("Class", "c1", "class_"),
        ("+/-", "c1", "c1"),
    ],
)
def test_param_names(label, slot, ident):
    assert _param_name(label, slot) == ident


# --- the generated classes ----------------------------------------------------------


def test_effect_defs_is_up_to_date():
    source = GEN.render(GEN.build(RELEASES), list(RELEASES))
    assert (ROOT / "src" / "wled_conductor" / "effect_defs.py").read_text() == source, (
        "run scripts/gen_effect_defs.py"
    )


def test_every_generated_class_is_declared_on_effects():
    assert list(Effects.__annotations__) == [c.key for c in EFFECTS]
    assert len(EFFECTS) == len({c.wled_name for c in EFFECTS})


def test_generated_classes_are_keyword_only_dataclasses():
    blink = effect_defs.Blink
    assert dataclasses.is_dataclass(blink)
    assert list(inspect.signature(blink).parameters) == ["speed", "duty_cycle"]
    assert [f.name for f in dataclasses.fields(blink)] == list(blink.params)
    with pytest.raises(TypeError):
        blink(40)
    with pytest.raises(TypeError, match="base class"):
        Effect(speed=1)


def test_generated_classes_record_release_ranges():
    assert effect_defs.Police.until == "0.15.5"
    assert effect_defs.Rotozoomer.since == "0.15.0"
    text = effect_defs.ScrollingText.params
    assert (text["overlay"].slot, text["overlay"].until) == ("o2", "0.15.5")
    assert (text["custom_font"].slot, text["custom_font"].since) == ("o2", "16.0.0")
    assert effect_defs.Freqmatrix.params["sensitivity"].formerly == ("sensivity",)
    assert "Formerly `sensivity`." in effect_defs.Freqmatrix.__doc__


def test_classes_carry_the_wled_docs_descriptions():
    assert "Displays rainbow colors along the whole strip." in effect_defs.Rainbow.__doc__
    # cleandoc(): Python 3.13+ strips docstring indentation, earlier versions keep it
    assert inspect.cleandoc(effect_defs.Rainbow.__doc__).startswith("Rainbow.\n\nDisplays")
    assert inspect.cleandoc(effect_defs.RollingBalls.__doc__).startswith(
        "Rolling Balls.\n\nFlags: ⋮ 1D."  # not on the page
    )
    assert "Like Chase but leaves trail of rainbow." in effect_defs.ChaseRainbow.__doc__


def test_effect_docstrings_carry_flags():
    assert "rocking to your tunes.\n\nFlags: ▦ 2D, ♫ audio-reactive (frequency).\n\nArgs:" in (
        inspect.cleandoc(effect_defs.Akemi.__doc__)
    )
    assert "Flags: ⋮ 1D.\n" in effect_defs.Android.__doc__
    assert "Flags: ⋮ 1D, ▦ 2D." in effect_defs.Palette.__doc__
    assert "Flags: ⋮ 1D, ♪ audio-reactive (volume)." in effect_defs.Gravcenter.__doc__
    assert "Flags: ⋮ 1D.\n" in effect_defs.FlowStripe.__doc__


def test_flags_and_defaults_are_read_as_wled_reads_them():
    meta = parse_effects(
        ["Android", "Solid", "Flow Stripe"], ["!,Width;!,!;!;;m12=1", "", "Hue speed,Effect speed;;!;pal=11"]
    )
    assert [[f["code"] for f in e["flags"]] for e in meta.values()] == [["1"], ["1"], ["1"]]
    assert meta[2]["defaults"] == {"pal": "11"}  # flags section skipped; defaults follow the last ";"
    assert effect_defs.Android.flags == frozenset({"1"})
    assert (effect_defs.FlowStripe.flags, effect_defs.FlowStripe.wled_defaults) == (frozenset({"1"}), {"pal": 11})


def test_generator_stops_on_unknown_flag_codes():
    with pytest.raises(SystemExit, match="unknown flag codes"):
        GEN.build({"16.0.1": {"FX_MODE_X": "X@!;;!;1z"}})


def test_a_stale_description_edit_stops_the_generator(monkeypatch):
    monkeypatch.setitem(GEN.DESCRIPTION_EDITS, "Rainbow", ("Not in the text", "x"))
    with pytest.raises(SystemExit, match="'Rainbow' no longer matches"):
        GEN.build(RELEASES)


def test_effect_docs_rows_are_cleaned():
    page = (
        "| ID | Effect | Description | Flags |\n"
        "|---|---|---|---|\n"
        '|   9 | Rainbow | Displays rainbow colors <br /> ![](https://x/FX_009.gif){ width="300" } | ⋮ |\n'
        "| 203 | **PS Pinball** | Pinball-style [bouncing](https://x) particles. <br /> | ⋮ |\n"
        "| 152 | Noise2D |  | ⋮ |\n"
    )
    assert GEN.parse_effect_docs(page) == {
        "Rainbow": "Displays rainbow colors.",
        "PS Pinball": "Pinball-style bouncing particles.",
    }


def test_an_unclassified_label_change_stops_the_generator(monkeypatch):
    monkeypatch.setattr(GEN, "REDEFINED", GEN.REDEFINED - {("Scrolling Text", "o2")})
    with pytest.raises(SystemExit, match="Scrolling Text: o2 is .*classify it"):
        GEN.build(RELEASES)


# --- a controller's catalog ----------------------------------------------------------


def test_known_effects_use_the_generated_classes():
    fx = catalog()
    assert fx.Rainbow is effect_defs.Rainbow
    assert fx.Rainbow is fx["Rainbow"] is fx[2]
    assert fx.SparklePlus is fx["Sparkle+"]
    assert fx.id_of(effect_defs.Rainbow) == 2
    assert "Rainbow" in fx and 2 in fx and "Nope" not in fx
    assert "Rainbow" in dir(fx) and "Rotozoomer" not in dir(fx)


def test_names_reported_twice_are_left_out():
    assert "RSVD" not in catalog()
    assert len(catalog()) == 7


def test_missing_effects_explain_themselves():
    fx = catalog("0.14.4", ["Solid", "Rainbow"])
    with pytest.raises(AttributeError, match=r"c0 \(WLED 0.14.4\) doesn't report Rotozoomer \(WLED 0.15.0\+\)"):
        fx.Rotozoomer
    with pytest.raises(AttributeError, match="did you mean Rainbow"):
        fx.Rainbw
    with pytest.raises(KeyError):
        fx[7]


def test_unknown_effects_get_a_runtime_class():
    names = ["Solid", "Usermod Swirl"]
    fx = Effects.from_metadata(parse_effects(names, ["", "!,Twist;;!"]), "c0", "16.0.1")
    swirl = fx.UsermodSwirl
    assert swirl not in EFFECTS and swirl.wled_name == "Usermod Swirl"
    assert list(swirl.params) == ["speed", "twist"]
    assert fx.seg_fields(swirl(twist=3)) == {"fx": 1, "ix": 3}
    assert swirl.__doc__.startswith("Usermod Swirl (effect 1 on c0).")


def test_params_of_shows_this_firmwares_controls():
    assert list(catalog("0.14.4").params_of(effect_defs.Scanner)) == ["speed", "fade_rate"]
    assert list(catalog("16.0.1").params_of(effect_defs.Scanner)) == [
        "speed", "trail", "delay", "dual", "bi_delay"
    ]
    old = catalog("0.14.0", ["Freqmatrix"])
    assert list(old.params_of(effect_defs.Freqmatrix))[-1] == "sensitivity"


# --- values ------------------------------------------------------------------------


def test_value_repr_values_and_unset_params():
    rb = effect_defs.Rainbow(speed=40)
    assert repr(rb) == "Rainbow(speed=40)"
    assert rb.values == {"speed": 40}
    assert rb.size is None


def test_slot_keys_are_not_parameters():
    with pytest.raises(TypeError):
        effect_defs.Rainbow(sx=40)


def test_values_are_checked():
    with pytest.raises(ValueError, match="0-255"):
        effect_defs.Rainbow(speed=256)
    with pytest.raises(ValueError, match="0-31"):
        effect_defs.Freqmatrix(sensitivity=32)
    with pytest.raises(TypeError, match="checkbox"):
        effect_defs.Scan(overlay=1)
    with pytest.raises(TypeError, match="slider"):
        effect_defs.Scan(speed=True)


def test_values_compare_and_hash():
    assert effect_defs.Rainbow(speed=1) == effect_defs.Rainbow(speed=1)
    assert effect_defs.Rainbow(speed=1) != effect_defs.Rainbow(speed=2)
    assert effect_defs.Rainbow(speed=1) != effect_defs.Rainbow.defaults(speed=1)
    assert len({effect_defs.Rainbow(speed=1), effect_defs.Rainbow(speed=1)}) == 1
    with pytest.raises(dataclasses.FrozenInstanceError):
        effect_defs.Rainbow(speed=1).speed = 2


def test_defaults_come_from_each_controllers_firmware():
    value = effect_defs.Scanner.defaults(speed=10)
    assert repr(value) == "Scanner.defaults(speed=10)"
    unset = {"c1": 128, "c2": 128, "c3": 16, "o1": False, "o2": False, "o3": False}
    assert catalog("0.14.4").seg_fields(value) == {"fx": 6, "sx": 10, "ix": 128, **unset}
    assert catalog("16.0.1").seg_fields(value) == {"fx": 6, "sx": 10, "ix": 128, **unset, "c1": 0}
    assert catalog().seg_fields(effect_defs.Aurora.defaults()) == {"fx": 4, "sx": 24, "ix": 128, **unset}


def test_defaults_set_the_slots_an_effect_reads_without_declaring():
    # Fireworks 1D on 16.0.1 declares only sx/ix, but its code reads o3
    # (blur); WLED's own effect switch resets it, so defaults() must too.
    fireworks = catalog(names=["Solid", "Fireworks 1D"])
    assert set(fireworks.params_of(effect_defs.Fireworks1D)) == {"gravity", "firing_side"}
    assert fireworks.seg_fields(effect_defs.Fireworks1D.defaults())["o3"] is False
    # PS Fire 1D's fxdata sets undeclared c3/o1/o2.
    fire = catalog(names=["Solid", "PS Fire 1D"])
    fields = fire.seg_fields(effect_defs.PSFire1D.defaults(cooling=10))
    assert {k: fields[k] for k in ("c1", "c3", "o1", "o2", "o3")} == {
        "c1": 10, "c3": 28, "o1": True, "o2": True, "o3": False
    }
    assert "pal" not in fields and "m12" not in fields


def test_with_palette_sets_the_effects_default_palette_only():
    c = catalog()
    aurora = effect_defs.Aurora.defaults(with_palette=True)
    assert aurora.with_palette and not effect_defs.Aurora.defaults().with_palette
    assert c.seg_fields(aurora)["pal"] == 50
    assert "pal" not in c.seg_fields(effect_defs.Aurora.defaults())
    assert "pal" not in c.seg_fields(effect_defs.Blink.defaults(with_palette=True))  # names none
    assert repr(effect_defs.Aurora.defaults(with_palette=True, speed=3)) == "Aurora.defaults(with_palette=True, speed=3)"
    assert aurora != effect_defs.Aurora.defaults()
    # Firenoise's own "Palette" checkbox is a parameter, not the option.
    fire = effect_defs.Firenoise.defaults(with_palette=True, palette=True)
    assert fire.values == {"palette": True} and fire.with_palette


# --- per-controller resolution -------------------------------------------------------


def test_seg_fields_use_each_controllers_ids():
    a = catalog()
    b = catalog(names=["Rainbow", "Solid", "Scan"], label="c1")
    rb = a.Rainbow(speed=40, size=200)
    assert a.seg_fields(rb) == {"fx": 2, "sx": 40, "ix": 200}
    assert b.seg_fields(rb) == {"fx": 0, "sx": 40, "ix": 200}
    assert a.seg_fields(a.Scan(overlay=False)) == {"fx": 3, "o2": False}


def test_renamed_controls_resolve_on_older_firmware():
    old = catalog("0.14.0", ["Solid", "Freqmatrix"])
    assert old.seg_fields(effect_defs.Freqmatrix(sensitivity=5)) == {"fx": 1, "c3": 5}
    seg = Segment(id=0, fx=1, sx=1, ix=2, c1=3, c2=4, c3=5)
    assert old.from_segment(seg) == effect_defs.Freqmatrix(
        speed=1, sound_effect=2, low_bin=3, high_bin=4, sensitivity=5
    )


def test_redefined_controls_only_work_on_their_releases():
    text = effect_defs.ScrollingText(overlay=True)
    assert catalog("0.15.5", ["Scrolling Text"]).seg_fields(text) == {"fx": 0, "o2": True}
    with pytest.raises(ValueError, match=r"c0 \(WLED 16.0.1\): Scrolling Text has no parameter 'overlay'"):
        catalog("16.0.1", ["Scrolling Text"]).seg_fields(text)


def test_seg_fields_reject_what_the_controller_lacks():
    small = catalog("0.14.4", ["Solid", "Rainbow"], label="small")
    with pytest.raises(ValueError, match="small .* doesn't report Blink"):
        small.seg_fields(effect_defs.Blink())
    with pytest.raises(ValueError, match="no parameter 'delay'"):
        catalog("0.14.4").seg_fields(effect_defs.Scanner(delay=3))


def test_from_segment():
    fx = catalog()
    seg = Segment(id=0, fx=3, sx=10, ix=4, o1=False, o2=True, c1=99)
    assert fx.from_segment(seg) == effect_defs.Scan(speed=10, num_dots=4, overlay=True)
    assert fx.from_segment(Segment(id=0, fx="r")) is None
    assert fx.from_segment(Segment(id=0, fx=99)) is None


# --- merging ---------------------------------------------------------------------------


def test_merge_offers_the_union():
    a = catalog("0.14.4", ["Solid", "Police"], label="c0")
    b = catalog("16.0.1", ["Solid", "Rotozoomer"], label="c1")
    inst = Effects.merge({"c0": a, "c1": b})
    assert isinstance(inst, Effects)
    assert [c.key for c in inst] == ["Solid", "Police", "Rotozoomer"]
    assert inst.Police is effect_defs.Police
    with pytest.raises(AttributeError, match=r"no controller reports Rainbow \(WLED 0.14.0\+\)"):
        inst.Rainbow
    with pytest.raises(TypeError, match="ids differ"):
        inst[0]
    with pytest.raises(TypeError, match="per controller"):
        inst.seg_fields(inst.Solid())


def test_merge_combines_runtime_classes_of_one_name():
    a = Effects.from_metadata(parse_effects(["Usermod Swirl"], ["!;;!"]), "c0")
    b = Effects.from_metadata(parse_effects(["Usermod Swirl"], ["!,Twist;;!"]), "c1")
    inst = Effects.merge({"c0": a, "c1": b})
    swirl = inst.UsermodSwirl
    assert list(swirl.params) == ["speed", "twist"]
    assert swirl.__doc__.startswith("Usermod Swirl (on c0, c1).")
    with pytest.raises(ValueError, match="no parameter 'twist'"):
        a.seg_fields(swirl(twist=1))


# --- Device and Installation -------------------------------------------------------------


def _blob(ip, version, names):
    blob = make_json_blob(ip, n_seg=2, seg_len=10)
    blob["info"]["ver"] = version
    blob["effects"], blob["fxdata"] = release(version, names)
    return blob


async def two_controllers(fake_wled):
    fake_wled._blobs["192.0.2.20"] = _blob(
        "192.0.2.20", "16.0.1", ["Solid", "Blink", "Rainbow", "Scan", "Aurora", "Freqmatrix"]
    )
    fake_wled._blobs["192.0.2.21"] = _blob(
        "192.0.2.21", "0.14.0", ["Solid", "Scan", "Rainbow", "Blink", "Freqmatrix"]
    )
    return await Installation.create({"c0": {"ip": "192.0.2.20"}, "c1": {"ip": "192.0.2.21"}})


async def test_device_set_effect_queues_id_and_slots(fake_wled):
    inst = await two_controllers(fake_wled)
    d = inst.c1
    assert isinstance(d.fx, Effects) and d.fx.version == "0.14.0"
    d.set_effect(d.fx.Rainbow(speed=40, size=9), seg_id=0)
    seg = d.state.seg[0]
    assert (seg.fx, seg.sx, seg.ix) == (2, 40, 9)
    with pytest.raises(ValueError, match="set both"):
        d.set_seg_kwargs(0, fx=d.fx.Rainbow(speed=40), sx=1)


async def test_with_palette_queues_the_palette_and_clashes_with_pal(fake_wled):
    inst = await two_controllers(fake_wled)
    d = inst.c0
    d.set_effect(d.fx.Aurora.defaults(with_palette=True), seg_id=0)
    assert (d.state.seg[0].fx, d.state.seg[0].pal) == (4, 50)
    with pytest.raises(ValueError, match="set both"):
        d.set_seg_kwargs(0, fx=d.fx.Aurora.defaults(with_palette=True), pal=3)


async def test_installation_resolves_a_value_per_controller(fake_wled):
    inst = await two_controllers(fake_wled)
    inst.seg(fx=inst.fx.Rainbow(speed=40, size=200), pal=11)
    assert [(s.fx, s.sx, s.ix, s.pal) for s in inst.c0.state.seg] == [(2, 40, 200, 11)] * 2
    assert [(s.fx, s.sx, s.ix, s.pal) for s in inst.c1.state.seg] == [(2, 40, 200, 11)] * 2
    inst.eff(inst.fx.Scan(num_dots=3))
    assert inst.c0.state.seg[0].fx == 3 and inst.c1.state.seg[0].fx == 1
    inst.eff(inst.fx.Freqmatrix(sensitivity=7))  # "Sensivity" on c1's 0.14.0
    assert inst.c0.state.seg[0].c3 == inst.c1.state.seg[0].c3 == 7


async def test_installation_queues_nothing_if_a_target_lacks_the_effect(fake_wled):
    inst = await two_controllers(fake_wled)
    before = [s.fx for s in inst.c0.state.seg]
    with pytest.raises(ValueError, match=r"c1 \(WLED 0.14.0\) doesn't report Aurora"):
        inst.seg(fx=inst.fx.Aurora(speed=3), bri=9)
    assert [s.fx for s in inst.c0.state.seg] == before
    assert all(s.bri != 9 for s in inst.c0.state.seg)


async def test_catalogs_build_on_first_use(fake_wled):
    inst = await two_controllers(fake_wled)
    assert inst.fx._loader is not None and inst.c0.fx._loader is not None
    assert "Rainbow" in dir(inst.fx)
    assert inst.fx._loader is None and inst.c0.fx._loader is None
    assert "Aurora" in inst.fx  # on c0 only
    assert inst.eff(5) is inst  # ids still work


async def test_notebook_completion_lists_effects(fake_wled):
    # VS Code notebooks run IPython's completer without Jedi, which won't
    # evaluate properties: fx must be a plain attribute.
    shell_mod = pytest.importorskip("IPython.core.interactiveshell")
    from IPython.core.completer import provisionalcompleter

    inst = await two_controllers(fake_wled)
    shell = shell_mod.InteractiveShell.instance()
    shell.user_ns["inst"] = inst
    for use_jedi in (False, True):
        shell.Completer.use_jedi = use_jedi
        for line in ("inst.fx.Rai", "inst.c1.fx.Rai"):
            with provisionalcompleter():
                got = {c.text.lstrip(".") for c in shell.Completer.completions(line, len(line))}
            assert "Rainbow" in got, (use_jedi, line, got)
