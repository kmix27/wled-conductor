"""segment_diff: the structured, field-by-field segment/state diff.
Pure-function tests -- no devices."""

import pytest

from wled_conductor.models import Segment, State
from wled_conductor.parse_effect_metadata import parse_effect_metadata, parse_effects
from wled_conductor.segment_diff import (
    STRUCTURAL_DEFAULTS,
    Category,
    DiffContext,
    DiffKind,
    Verdict,
    diff_segments,
    diff_states,
    effect_relevance,
    layout_command_fields,
)

LAYOUT, LIVE, LOOK = DiffKind.LAYOUT, DiffKind.LIVE, DiffKind.LOOK

# Solid is undeclared (""), Blink uses sx/ix and no colours/palette,
# Breathe uses sx/ix + slots 0-1 + palette, an audio effect uses sx + si.
EFFECTS = parse_effects(
    ["Solid", "Blink", "Breathe", "Pulse Audio"],
    ["", "!,!;;;1", "!,!;!,!;!;1", "!;!;!;1v"],
)


def live_seg(**kw):
    """A fully reported live segment (every field WLED serializes)."""
    base = dict(
        id=0, start=0, stop=50, len=50, grp=1, spc=0, of=0, on=True, frz=False,
        bri=255, cct=127, set=0, col=[[255, 160, 0], [0, 0, 0], [0, 0, 0]],
        fx=0, sx=128, ix=128, pal=0, c1=128, c2=128, c3=16, sel=False,
        rev=False, mi=False, o1=False, o2=False, o3=False, si=0, m12=0,
    )
    base.update(kw)
    return Segment(**base)


def ctx(**kw):
    kw.setdefault("effects", EFFECTS)
    return DiffContext(**kw)


# --- layout_command_fields / LAYOUT --------------------------------------------


def test_layout_command_fields_fills_firmware_defaults_and_cfg_name():
    fields = layout_command_fields("left", Segment(id=0, start=0, stop=50, rev=True, n="other"))
    assert fields == {"start": 0, "stop": 50, "n": "left", **STRUCTURAL_DEFAULTS, "rev": True}
    assert "startY" not in fields
    assert layout_command_fields("m", Segment(start=0, stop=4, tp=True))["tp"] is True


def test_layout_diff_equal_after_default_normalization():
    entry = Segment(id=0, start=0, stop=50)  # nothing structural authored
    live = live_seg(n="left", bm=0)
    d = diff_segments(entry, live, LAYOUT, ctx(), name="left")
    assert d.equal and d.records == ()


def test_layout_diff_normalizes_offset_and_zero_grouping_like_firmware():
    live = live_seg(n="left", of=45, grp=1, spc=0)
    # -5 on a 50-px segment is stored as 45 (json.cpp deserializeSegment)
    assert diff_segments(Segment(id=0, start=0, stop=50, of=-5), live, LAYOUT, ctx(), name="left").equal
    # 95 wraps: 95 % 50 = 45
    assert diff_segments(Segment(id=0, start=0, stop=50, of=95), live, LAYOUT, ctx(), name="left").equal
    # grp=0 is coerced to grp=1, spc=0
    assert diff_segments(Segment(id=0, start=0, stop=50, of=45, grp=0, spc=3), live, LAYOUT, ctx(), name="left").equal


@pytest.mark.parametrize("entry_of", [None, 0])
def test_layout_diff_offset_the_layout_doesnt_set_is_info(entry_of):
    live = live_seg(n="left", of=30)
    d = diff_segments(Segment(id=0, start=0, stop=50, of=entry_of), live, LAYOUT, ctx(), name="left")
    assert d["of"].verdict is Verdict.INFO and (d["of"].a, d["of"].b) == (0, 30)
    assert d.equal


def test_layout_diff_offset_the_layout_sets_is_drift():
    live = live_seg(n="left", of=30)
    d = diff_segments(Segment(id=0, start=0, stop=50, of=8), live, LAYOUT, ctx(), name="left")
    assert d["of"].verdict is Verdict.DRIFT and (d["of"].a, d["of"].b) == (8, 30)
    assert not d.equal


def test_layout_diff_structural_and_geometry_drift():
    live = live_seg(n="left", rev=True, stop=60, len=60)
    d = diff_segments(Segment(id=0, start=0, stop=50), live, LAYOUT, ctx(), name="left")
    assert d["rev"].verdict is Verdict.DRIFT and d["rev"].category is Category.STRUCTURAL
    assert d["stop"].verdict is Verdict.DRIFT and d["stop"].category is Category.GEOMETRY
    assert not d.blocked  # layout-vs-device geometry is drift, not block


def test_layout_diff_ignores_appearance_entirely():
    live = live_seg(n="left", fx=2, pal=9, bri=10, on=False, col=[[1, 2, 3]], sx=1)
    entry = Segment(id=0, start=0, stop=50, fx=5, pal=1)  # stray appearance on the entry
    assert diff_segments(entry, live, LAYOUT, ctx(), name="left").records == ()


def test_layout_diff_name_rename_and_clear_are_drift_with_cfg_wins_reason():
    d = diff_segments(Segment(id=0, start=0, stop=50), live_seg(n="porch"), LAYOUT, ctx(), name="left")
    assert d["n"].verdict is Verdict.DRIFT
    assert d["n"].a == "left" and d["n"].b == "porch"
    assert "CFG name wins" in d["n"].reason
    cleared = diff_segments(Segment(id=0, start=0, stop=50), live_seg(), LAYOUT, ctx(), name="left")
    assert cleared["n"].b == "" and "cleared" in cleared["n"].reason


def test_layout_diff_cfg_name_beats_entry_n():
    entry = Segment(id=0, start=0, stop=50, n="bottom_seg")
    assert diff_segments(entry, live_seg(n="bottom"), LAYOUT, ctx(), name="bottom").equal


def test_layout_diff_name_truncated_the_way_the_device_stores_it():
    long_name = "x" * 40
    live = live_seg(n="x" * 32)
    assert diff_segments(Segment(id=0, start=0, stop=50), live, LAYOUT, ctx(name_max_len=32), name=long_name).equal
    assert not diff_segments(Segment(id=0, start=0, stop=50), live, LAYOUT, ctx(name_max_len=64), name=long_name).equal


def test_layout_diff_blend_mode_pre16_is_info_not_drift():
    pre16 = live_seg(n="ov")  # bm neither parsed nor reported before 16.0
    d = diff_segments(Segment(id=0, start=0, stop=50, bm=3), pre16, LAYOUT, ctx(), name="ov")
    assert d["bm"].verdict is Verdict.INFO and "16+" in d["bm"].reason
    # bm 0 (the default) vs absent is no difference at all
    assert diff_segments(Segment(id=0, start=0, stop=50), pre16, LAYOUT, ctx(), name="ov").equal
    v16 = live_seg(n="ov", bm=2)
    assert diff_segments(Segment(id=0, start=0, stop=50), v16, LAYOUT, ctx(), name="ov")["bm"].verdict is Verdict.DRIFT


def test_layout_diff_skips_2d_fields_on_1d_and_unauthored_ones():
    live = live_seg(n="a", m12=3)  # m12 is always serialized, meaningless on 1D
    assert diff_segments(Segment(id=0, start=0, stop=50), live, LAYOUT, ctx(), name="a").equal
    # on a matrix, only 2D fields the entry authored are compared
    d = diff_segments(Segment(id=0, start=0, stop=50, tp=True), live_seg(n="a", tp=False, m12=3),
                      LAYOUT, ctx(is_matrix=True), name="a")
    assert [r.field for r in d.records] == ["tp"]


# --- LIVE: effect-relative gating ------------------------------------------------


def test_live_param_gated_by_active_effect_metadata():
    a = live_seg(fx=1, sx=100, c1=10)
    b = live_seg(fx=1, sx=200, c1=20)  # Blink uses sx/ix only
    d = diff_segments(a, b, LIVE, ctx())
    assert d["sx"].verdict is Verdict.DRIFT
    assert d["c1"].verdict is Verdict.IGNORE and "doesn't use" in d["c1"].reason
    assert [r.field for r in d.significant] == ["sx"]


def test_live_undeclared_effect_uses_ui_fallback_not_nothing():
    """Solid's fxdata is "" -- WLED's UI then shows speed/intensity, all
    three colour slots and the palette, so those are compared."""
    a = live_seg(fx=0, sx=10, c1=10, pal=0, col=[[0, 0, 0], [0, 0, 0], [0, 0, 0]])
    b = live_seg(fx=0, sx=20, c1=20, pal=4, col=[[0, 0, 0], [0, 0, 0], [9, 9, 9]])
    d = diff_segments(a, b, LIVE, ctx())
    assert d["sx"].verdict is Verdict.DRIFT and "no metadata" in d["sx"].reason
    assert d["c1"].verdict is Verdict.IGNORE
    assert d["pal"].verdict is Verdict.DRIFT
    assert d["col[2]"].verdict is Verdict.DRIFT


def test_live_missing_metadata_never_suppresses():
    d = diff_segments(live_seg(fx=7, c1=1), live_seg(fx=7, c1=2), LIVE, DiffContext())
    assert d["c1"].verdict is Verdict.DRIFT and "unknown" in d["c1"].reason


def test_live_effect_change_reports_new_effects_fields_as_info():
    a = live_seg(fx=1, pal=0, sx=10, col=[[1, 1, 1], [0, 0, 0], [0, 0, 0]])
    b = live_seg(fx=2, pal=9, sx=20, col=[[2, 2, 2], [0, 0, 0], [3, 3, 3]])  # Blink -> Breathe
    d = diff_segments(a, b, LIVE, ctx())
    assert d["fx"].verdict is Verdict.DRIFT and d["fx"].reason == "Blink -> Breathe"
    assert d["pal"].verdict is Verdict.INFO and "along with the effect" in d["pal"].reason
    assert d["sx"].verdict is Verdict.INFO
    assert d["col[0]"].verdict is Verdict.INFO
    assert d["col[2]"].verdict is Verdict.IGNORE  # Breathe doesn't use slot 2
    back = diff_segments(b, a, LIVE, ctx())  # Breathe -> Blink: Blink has no palette
    assert back["pal"].verdict is Verdict.IGNORE


# Rainbow uses a palette and declares no colour slots.
PAL_EFFECTS = parse_effects(["Solid", "Blink", "Breathe", "Rainbow"], ["", "!,!;;;1", "!,!;!,!;!;1", "!,Size;;!"])
RED, BLUE = [255, 0, 0], [0, 0, 255]


@pytest.mark.parametrize(
    "pal, used",
    [(2, {0}), (3, {0, 1}), (4, {0, 1, 2}), (5, {0, 1, 2}), (6, set()), (0, set())],
)
def test_colour_slots_count_when_a_colour_palette_draws_from_them(pal, used):
    """Palettes 2-5 are built from the segment's colours, so an effect that
    uses a palette shows those slots even though it declares none."""
    for slot in range(3):
        col = [RED, RED, RED]
        col[slot] = BLUE
        d = diff_segments(
            live_seg(fx=3, pal=pal, col=[RED, RED, RED]), live_seg(fx=3, pal=pal, col=col),
            LIVE, ctx(effects=PAL_EFFECTS),
        )
        rec = d[f"col[{slot}]"]
        if slot in used:
            assert rec.verdict is Verdict.DRIFT and f"palette {pal}" in rec.reason
        else:
            assert rec.verdict is Verdict.IGNORE


def test_colour_palette_slots_add_to_the_effects_own():
    # Breathe declares slots 0-1; "* Color Gradient" also draws from slot 2.
    a = live_seg(fx=2, pal=4, col=[RED, RED, RED])
    b = live_seg(fx=2, pal=4, col=[RED, RED, BLUE])
    assert diff_segments(a, b, LIVE, ctx(effects=PAL_EFFECTS))["col[2]"].verdict is Verdict.DRIFT


def test_colour_palette_slots_after_an_effect_change_follow_the_new_effect():
    blink = live_seg(fx=1, pal=3, col=[RED, RED, RED])
    rainbow = live_seg(fx=3, pal=3, col=[RED, BLUE, RED])
    to_rainbow = diff_segments(blink, rainbow, LIVE, ctx(effects=PAL_EFFECTS))
    assert to_rainbow["col[1]"].verdict is Verdict.INFO  # Rainbow draws it through palette 3
    # Blink uses no palette, so palette 3 draws nothing from slot 1.
    to_blink = diff_segments(rainbow, blink, LIVE, ctx(effects=PAL_EFFECTS))
    assert to_blink["col[1]"].verdict is Verdict.IGNORE


def test_live_audio_si_only_matters_for_audio_effects():
    assert diff_segments(live_seg(fx=3, si=0), live_seg(fx=3, si=2), LIVE, ctx())["si"].verdict is Verdict.DRIFT
    assert diff_segments(live_seg(fx=1, si=0), live_seg(fx=1, si=2), LIVE, ctx())["si"].verdict is Verdict.IGNORE


def test_live_geometry_change_blocks():
    d = diff_segments(live_seg(), live_seg(start=10), LIVE, ctx())
    assert d.blocked and d.worst is Verdict.BLOCK
    assert d["start"].category is Category.GEOMETRY


def test_live_transient_and_brightness_verdicts():
    d = diff_segments(live_seg(on=True, sel=False, bri=255), live_seg(on=False, sel=True, bri=100), LIVE, ctx())
    assert d["on"].verdict is Verdict.INFO
    assert d["sel"].verdict is Verdict.IGNORE
    assert d["bri"].verdict is Verdict.DRIFT


# --- normalization --------------------------------------------------------------


def test_colors_rgb_rgbw_hex_normalize_equal():
    rgb = live_seg(fx=2, col=[[255, 0, 0], [0, 0, 0], [0, 0, 0]])
    rgbw = live_seg(fx=2, col=[[255, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]])
    hexed = live_seg(fx=2, col=["FF0000", "000000", "000000"])
    assert diff_segments(rgb, rgbw, LIVE, ctx()).equal
    assert diff_segments(hexed, rgb, LIVE, ctx()).equal
    w = live_seg(fx=2, col=["FF000010", "000000", "000000"])  # RRGGBBWW
    assert diff_segments(w, rgbw, LIVE, ctx())["col[0]"].b == (255, 0, 0, 0)


def test_colors_kelvin_and_random_are_unresolved():
    d = diff_segments(live_seg(fx=2, col=[2700, [0, 0, 0], "r"]), live_seg(fx=2), LIVE, ctx())
    assert d["col[0]"].verdict is Verdict.UNRESOLVED and "kelvin" in d["col[0]"].reason
    kelvin_zero = live_seg(fx=2, col=[0, [0, 0, 0], [0, 0, 0]])
    assert diff_segments(kelvin_zero, live_seg(fx=2, col=[[0, 0, 0], [0, 0, 0], [0, 0, 0]]), LIVE, ctx()).equal


def test_cct_kelvin_and_si_clamp_normalization():
    assert diff_segments(live_seg(cct=2700), live_seg(cct=25), LIVE, ctx()).equal  # (2700-1900)>>5
    old = ctx(version=(0, 14, 4))
    assert diff_segments(live_seg(fx=3, si=3), live_seg(fx=3, si=1), LIVE, old).equal  # 0.14 clamps 0-1


# --- light capabilities ------------------------------------------------------------


def test_lc_gates_cct_palette_and_colors():
    no_cct = live_seg(fx=2, cct=0, lc=0x01)
    d = diff_segments(no_cct, live_seg(fx=2, cct=200, lc=0x01), LIVE, ctx())
    assert d["cct"].verdict is Verdict.IGNORE
    white_only = diff_segments(live_seg(fx=2, pal=1, lc=0x02), live_seg(fx=2, pal=2, lc=0x02), LIVE, ctx())
    assert white_only["pal"].verdict is Verdict.IGNORE
    on_off = diff_segments(live_seg(fx=2, lc=0), live_seg(fx=2, col=[[1, 1, 1]], lc=0), LIVE, ctx())
    assert on_off["col[0]"].verdict is Verdict.IGNORE


def test_lc_unknown_compares_and_device_lc_proves_absence():
    unknown = diff_segments(live_seg(cct=0), live_seg(cct=200), LIVE, ctx())
    assert unknown["cct"].verdict is Verdict.DRIFT and "unknown" in unknown["cct"].reason
    no_cct_anywhere = diff_segments(live_seg(cct=0), live_seg(cct=200), LIVE, ctx(device_lc=0x03))
    assert no_cct_anywhere["cct"].verdict is Verdict.IGNORE


def test_context_from_json_uses_positional_seglc_only_when_counts_agree():
    base = {
        "state": {"seg": [{"id": 0, "start": 0, "stop": 5}, {"id": 2, "start": 5, "stop": 9}]},
        "info": {"ver": "0.14.4", "arch": "esp8266", "leds": {"count": 9, "seglc": [1, 7], "lc": 7}},
        "palettes": ["Default"] * 71,
    }
    c = DiffContext.from_json(base)
    assert c.seg_lc == {0: 1, 2: 7}
    assert c.version == (0, 14, 4) and c.name_max_len == 32 and c.builtin_palette_count == 71
    base["info"]["leds"]["seglc"] = [1]  # stale/mismatched -> not trusted
    assert DiffContext.from_json(base).seg_lc == {}
    v16 = {"state": {"seg": [{"id": 0, "lc": 3}]}, "info": {"leds": {}}}
    assert DiffContext.from_json(v16).seg_lc == {0: 3}


# --- LOOK and cross-device --------------------------------------------------------


def test_look_segment_brightness_is_per_device_and_on_is_part_of_the_look():
    d = diff_segments(live_seg(bri=255, on=True), live_seg(bri=90, on=False, start=5), LOOK, ctx())
    assert d["bri"].verdict is Verdict.PER_DEVICE
    assert d["on"].verdict is Verdict.DRIFT
    assert "start" not in d  # geometry isn't part of a look


def test_look_offset_across_different_lengths_is_info():
    d = diff_segments(live_seg(of=3), live_seg(start=0, stop=80, of=7), LOOK, ctx())
    assert d["of"].verdict is Verdict.INFO


V14_EFFECTS = parse_effects(["Solid", "Meteor Smooth"], ["", "!,!;!;!;1"])
V16_EFFECTS = parse_effects(["Solid", "Copy", "Meteor Smooth"], ["", "!;;;1", "!,!;!;!;1"])


def _ctx14(**kw):
    return DiffContext(label="t0", identity="aa", version=(0, 14, 4), effects=V14_EFFECTS,
                       builtin_palette_count=71, mutable_palettes={255: "custom"}, **kw)


def _ctx16(**kw):
    return DiffContext(label="t2", identity="bb", version=(16, 0, 1), effects=V16_EFFECTS,
                       builtin_palette_count=72, mutable_palettes={200: "custom"}, **kw)


def test_cross_device_fx_compared_by_name_not_id():
    same = diff_segments(live_seg(fx=1), live_seg(fx=2), LOOK, _ctx14(), _ctx16())  # Meteor Smooth both
    assert "fx" not in same
    diff = diff_segments(live_seg(fx=1), live_seg(fx=1), LOOK, _ctx14(), _ctx16())  # same id, different effect
    assert diff["fx"].verdict is Verdict.DRIFT and "compared by name" in diff["fx"].reason
    unknown = diff_segments(live_seg(fx=9), live_seg(fx=1), LOOK, _ctx14(), _ctx16())
    assert unknown["fx"].verdict is Verdict.UNRESOLVED


def test_cross_device_palette_identity():
    s = lambda pal, fx: live_seg(fx=fx, pal=pal)
    assert "pal" not in diff_segments(s(30, 1), s(30, 2), LOOK, _ctx14(), _ctx16())  # built-in, portable
    assert diff_segments(s(30, 1), s(31, 2), LOOK, _ctx14(), _ctx16())["pal"].verdict is Verdict.DRIFT
    only16 = diff_segments(s(71, 2), s(71, 1), LOOK, _ctx16(), _ctx14())
    assert only16["pal"].verdict is Verdict.UNRESOLVED and "built-in on one side" in only16["pal"].reason
    custom = diff_segments(s(255, 1), s(200, 2), LOOK, _ctx14(), _ctx16())
    assert custom["pal"].verdict is Verdict.UNRESOLVED and "no cross-device identity" in custom["pal"].reason


def test_cross_device_palette_identity_hook_resolves_custom_palettes():
    same_content = lambda pid: "hash-1"
    d = diff_segments(live_seg(fx=1, pal=255), live_seg(fx=2, pal=200), LOOK,
                      _ctx14(palette_identity=same_content), _ctx16(palette_identity=same_content))
    assert "pal" not in d


def test_same_identity_look_is_not_cross_device():
    c = ctx(identity="aa", builtin_palette_count=71)
    assert diff_segments(live_seg(fx=2, pal=250), live_seg(fx=2, pal=250), LOOK, c, c).equal


# --- effect metadata --------------------------------------------------------------


def test_parser_declared_flag_and_numeric_palette_section():
    assert parse_effect_metadata("Solid", 0, "")["declared"] is False
    police = parse_effect_metadata("Police", 48, "!,!;!,!;0;1")  # 0.14.4
    assert police["declared"] is True and "palette" not in police
    assert effect_relevance(police, 48).palette is False


def test_undeclared_high_id_effect_gets_all_five_sliders():
    rel = effect_relevance(parse_effect_metadata("Sound Thing", 130, ""), 130)
    assert rel.params == frozenset({"sx", "ix", "c1", "c2", "c3"})
    assert effect_relevance(None, 5) is None


# --- state-level ------------------------------------------------------------------


def test_diff_states_state_fields_and_segment_sets():
    a = State(on=True, bri=128, ps=3, seg=[live_seg(id=0), live_seg(id=1, start=50, stop=100)])
    b = State(on=True, bri=200, ps=None, seg=[live_seg(id=0, rev=True), live_seg(id=2, start=100, stop=150)])
    d = diff_states(a, b, LIVE, ctx())
    assert [(r.field, r.verdict) for r in d.state] == [("bri", Verdict.DRIFT)]  # ps is runtime, never compared
    assert d.segments[0]["rev"].verdict is Verdict.DRIFT
    assert d.added == (2,) and d.removed == (1,)
    assert not d.equal and d.worst is Verdict.DRIFT
    assert "segments only on" in d.summary()


def test_diff_states_accepts_snapshot_dicts():
    snap = State(on=True, bri=10, seg=[live_seg()]).todict()
    assert diff_states(snap, snap, LIVE, ctx()).equal


def test_segment_diff_helpers():
    d = diff_segments(live_seg(fx=1, sx=1, c1=1), live_seg(fx=1, sx=2, c1=2, start=3), LIVE, ctx())
    assert d.worst is Verdict.BLOCK
    assert "c1" in d and "ix" not in d
    assert {r.field for r in d.with_verdict(Verdict.IGNORE)} == {"c1"}
    assert set(d.by_category()) == {Category.GEOMETRY, Category.APPEARANCE}
    assert "[ignore]" in d.summary(include_ignored=True) and "[ignore]" not in d.summary()
    with pytest.raises(KeyError):
        d["pal"]


def test_dormant_beats_not_reported_and_unresolvable():
    """A field the effect doesn't use is IGNORE even when one side didn't
    report it or holds a value that can't be normalized."""
    a = live_seg(fx=1, c1=None, col=[[1, 1, 1], [0, 0, 0], [0, 0, 0]])
    b = live_seg(fx=1, c1=40, col=[[1, 1, 1], [0, 0, 0], "r"])  # Blink: no c1, no colour slots
    d = diff_segments(a, b, LIVE, ctx())
    assert d["c1"].verdict is Verdict.IGNORE
    assert d["col[2]"].verdict is Verdict.IGNORE
    # but a used field that one side didn't report is INFO, not drift
    d2 = diff_segments(live_seg(fx=1, sx=None), live_seg(fx=1, sx=40), LIVE, ctx())
    assert d2["sx"].verdict is Verdict.INFO and "not reported" in d2["sx"].reason


# --- INFO rows don't count; applied vs CFG ---


def test_info_rows_are_shown_but_do_not_make_segments_unequal():
    from wled_conductor.segment_diff import DiffKind, Verdict, diff_segments

    a = Segment(id=0, start=0, stop=10, on=True)
    b = Segment(id=0, start=0, stop=10, on=False)  # transient: INFO in LIVE
    d = diff_segments(a, b, DiffKind.LIVE)
    assert [r.verdict for r in d.records] == [Verdict.INFO]
    assert d.significant and not d.counted
    assert d.equal


def test_info_only_state_differences_are_equal():
    from wled_conductor.segment_diff import DiffKind, diff_states

    a = State(on=True, nl={"on": False}, seg=[Segment(id=0, start=0, stop=10)])
    b = State(on=True, nl={"on": True}, seg=[Segment(id=0, start=0, stop=10)])
    d = diff_states(a, b, DiffKind.LIVE)
    assert d.state and d.equal
    assert "state.nl" in d.summary()


def test_layout_entries_changes_pairs_by_id():
    from wled_conductor.segment_diff import Verdict, layout_command_fields, layout_entries_changes

    applied = [
        {"id": 0, **layout_command_fields("a", Segment(id=0, start=0, stop=10))},
        {"id": 1, **layout_command_fields("b", Segment(id=1, start=10, stop=20))},
        {"id": 2, **layout_command_fields("c", Segment(id=2, start=20, stop=30))},
    ]
    cfg = [
        ("a", Segment(id=0, start=0, stop=10)),                 # unchanged
        ("b2", Segment(id=1, start=10, stop=25, of=3)),         # renamed + stop + of
        ("d", Segment(id=3, start=30, stop=40, startY=0), {"t"}),  # new id (tags ignored)
    ]
    changes, added, removed = layout_entries_changes(applied, cfg)
    assert list(changes) == ["b2"]
    assert [(r.field, r.a, r.b) for r in changes["b2"]] == [("stop", 20, 25), ("of", 0, 3), ("n", "b", "b2")]
    assert all(r.verdict is Verdict.DRIFT for r in changes["b2"])
    assert (added, removed) == (["d"], ["c"])
    # a 2D field only one side authors counts as a change too
    changes, _, _ = layout_entries_changes(applied[:1], [("a", Segment(id=0, start=0, stop=10, startY=2))])
    assert [(r.field, r.a, r.b) for r in changes["a"]] == [("startY", None, 2)]
