"""Parse WLED's /json/fxdata effect-metadata strings into something usable.

Each entry in the fxdata list is a compact, semicolon-delimited string:

    <params>;<colors>;<palette>;<flags>;<defaults>

e.g. Aurora's metadata is ``"!,!;;!;1;sx=24,pal=50"``. See
https://kno.wled.ge/interfaces/json-api/ ("Effect metadata") for the spec.

Usage:

    names = [...]     # from the plain /json "effects" array
    fx_data = [...]    # from GET /json/fxdata, same order/length as `names`

    effects = parse_effects(names, fx_data)   # {id: {...}}, indexed by fx id
    effects[9]["name"]           # -> "Aurora"
    effects[9]["params"]["sx"]   # -> {"label": "Effect speed", "kind": "slider"} (only if Aurora uses sx)
    effects[9]["defaults"]       # -> {"sx": "24", "pal": "50"}

    # Disabled/unused controls are left out entirely rather than listed with
    # enabled=False -- "c2" not in effects[9]["params"] means Aurora ignores it.
    # EXCEPT for an undeclared effect (empty fxdata string, e.g. "Solid"):
    # effects[0]["declared"] is False, and "no params" there means "no
    # metadata", not "uses nothing" -- see parse_effect_metadata().

    # name -> id lookup, built the same way as any other reverse index:
    name_to_id = {e["name"]: fx_id for fx_id, e in effects.items()}
"""

from __future__ import annotations

# Section 1 ("<params>"): up to 5 sliders, then up to 3 checkboxes, in this
# fixed order -- these are exactly Segment's fx/sx/ix/c1/c2/c3/o1/o2/o3
# fields in wled_control's models.py.
_PARAM_FIELDS = ["sx", "ix", "c1", "c2", "c3", "o1", "o2", "o3"]
_PARAM_DEFAULT_LABELS = [
    "Effect speed",
    "Effect intensity",
    "Custom 1",
    "Custom 2",
    "Custom 3",
    "Option 1",
    "Option 2",
    "Option 3",
]
_PARAM_KINDS = ["slider"] * 5 + ["checkbox"] * 3

# Section 2 ("<colors>"): up to 3 color slots -> Segment.col[0..2].
_COLOR_FIELDS = ["col0", "col1", "col2"]
_COLOR_DEFAULT_LABELS = ["Fx", "Bg", "Cs"]

# Section 4 ("<flags>"): single characters, not comma-separated.
_FLAG_DESCRIPTIONS = {
    "0": "works on a single LED",
    "1": "optimized for 1D LED strips",
    "2": "requires a 2D matrix",
    "v": "audio-reactive (volume)",
    "f": "audio-reactive (frequency)",
}


def _parse_labeled_slots(section: str, field_names: list[str], default_labels: list[str]) -> dict:
    """Shared logic for sections 1 and 2: comma-separated positional labels.
    A missing position or an empty label means that slot is disabled --
    excluded from the result entirely. "!" means use the default label;
    anything else is a custom label."""
    raw = section.split(",") if section else []
    slots = {}
    for i, field in enumerate(field_names):
        label = raw[i] if i < len(raw) else ""
        if label == "":
            continue  # disabled -- leave it out
        slots[field] = default_labels[i] if label == "!" else label
    return slots


def parse_effect_metadata(name: str, fx_id: int, meta: str) -> dict:
    """Parse one effect's name + id + raw /json/fxdata string into a
    structured description of its usable parameters. Disabled/unused
    controls (sliders, checkboxes, colors, palette) are left out of the
    result rather than included with an enabled=False flag -- if a field
    isn't a key in `params`/`colors`, or "palette" is missing entirely,
    the effect doesn't use it.

    That reading only holds for a *declared* effect. An empty metadata
    string (no ``@`` section in the firmware's mode data -- Solid and
    Oscillate on 16.0.1) means "undeclared", and WLED's own UI then shows
    a default set instead (``index.js``: ``controlDefined =
    fxdata[idx].length``; speed + intensity, all three colour slots, the
    palette). ``"declared"`` records which case this is, so consumers
    (``segment_diff.effect_relevance()``) don't read an undeclared effect
    as using nothing.

    A numeric palette section (e.g. 0.14.4's Police, ``"0"``) hides the
    palette control in the UI (``isNaN(paOnOff[0])`` is false), so it's
    treated as "no palette", not as a label."""
    sections = meta.split(";")
    sections += [""] * (5 - len(sections))  # tolerate trailing sections WLED omits
    params_section, colors_section, palette_section, flags_section, defaults_section = sections[:5]

    param_labels = _parse_labeled_slots(params_section, _PARAM_FIELDS, _PARAM_DEFAULT_LABELS)
    kind_by_field = dict(zip(_PARAM_FIELDS, _PARAM_KINDS))
    params = {
        field: {"label": label, "kind": kind_by_field[field]}
        for field, label in param_labels.items()
    }

    color_labels = _parse_labeled_slots(colors_section, _COLOR_FIELDS, _COLOR_DEFAULT_LABELS)
    colors = {field: {"label": label} for field, label in color_labels.items()}

    result = {
        "id": fx_id,
        "name": name,
        "params": params,
        "colors": colors,
        "flags": [
            {"code": ch, "description": _FLAG_DESCRIPTIONS.get(ch, "unknown flag")}
            for ch in flags_section
        ],
        "defaults": {
            k: v
            for pair in defaults_section.split(",")
            if "=" in pair
            for k, v in [pair.split("=", 1)]
        },
        "raw": meta,
        "declared": meta != "",
    }

    if palette_section == "!":
        result["palette"] = {"label": "Palette"}
    elif palette_section != "" and not _is_numeric(palette_section):
        result["palette"] = {"label": palette_section}
    # else: effect doesn't use palettes (or forces one: a numeric section)
    # -- "palette" key left out entirely

    return result


def _is_numeric(s: str) -> bool:
    try:
        float(s)
    except ValueError:
        return False
    return True


def parse_effects(names: list[str], fx_data: list[str]) -> dict:
    """Build an id -> parsed-metadata map from parallel `effects` / `fxdata`
    lists (as returned by WLED's plain /json response and GET /json/fxdata,
    respectively -- same order, same length). Indexed by id rather than name
    since id is what you actually set on a segment's `fx` field -- name is
    just along for the ride inside each entry.

    Raises ValueError if the two lists don't line up, since a silent
    length mismatch would quietly mis-map names to the wrong effect ids.
    """
    if len(names) != len(fx_data):
        raise ValueError(
            f"names ({len(names)}) and fx_data ({len(fx_data)}) must be the "
            "same length and in the same order -- they're meant to be "
            "index-aligned by effect id."
        )
    return {
        fx_id: parse_effect_metadata(name, fx_id, meta)
        for fx_id, (name, meta) in enumerate(zip(names, fx_data))
    }


if __name__ == "__main__":
    # Quick self-check against the documented Aurora example, plus a couple
    # of synthetic entries exercising checkboxes/colors/flags/edge cases.
    names = ["Solid", "Aurora", "Fireworks 1D", "Custom Thing"]
    fx_data = [
        "",  # Solid: no params, no colors, no palette, no flags, no defaults
        "!,!;;!;1;sx=24,pal=50",  # documented example
        "!,!,,,,!,,;!,!,Cs;!;1v",  # speed+intensity sliders, 1 checkbox, 2 colors, palette on, 1D+volume-reactive
        "Rate,Glow,Custom C;My Color;;0f",  # custom labels, single-LED + frequency-reactive, no palette
    ]

    effects = parse_effects(names, fx_data)

    aurora = effects[1]
    assert aurora["name"] == "Aurora"
    assert aurora["params"] == {
        "sx": {"label": "Effect speed", "kind": "slider"},
        "ix": {"label": "Effect intensity", "kind": "slider"},
    }
    assert "c1" not in aurora["params"]
    assert aurora["colors"] == {}  # empty colors section -> none enabled
    assert aurora["palette"] == {"label": "Palette"}
    assert aurora["flags"] == [{"code": "1", "description": "optimized for 1D LED strips"}]
    assert aurora["defaults"] == {"sx": "24", "pal": "50"}

    assert effects[0]["name"] == "Solid"
    assert effects[0]["declared"] is False  # "" = undeclared, not "uses nothing"
    assert aurora["declared"] is True
    assert "palette" not in parse_effect_metadata("Police", 0, "!,!;!,!;0;1")
    assert effects[0]["params"] == {}
    assert effects[0]["colors"] == {}
    assert "palette" not in effects[0]  # no palette section -> key left out
    assert effects[0]["flags"] == []
    assert effects[0]["defaults"] == {}

    fw = effects[2]
    assert fw["name"] == "Fireworks 1D"
    assert fw["params"] == {
        "sx": {"label": "Effect speed", "kind": "slider"},
        "ix": {"label": "Effect intensity", "kind": "slider"},
        "o1": {"label": "Option 1", "kind": "checkbox"},
    }
    assert "o2" not in fw["params"] and "c1" not in fw["params"]
    assert fw["colors"] == {
        "col0": {"label": "Fx"},
        "col1": {"label": "Bg"},
        "col2": {"label": "Cs"},
    }
    assert [f["code"] for f in fw["flags"]] == ["1", "v"]

    custom = effects[3]
    assert custom["name"] == "Custom Thing"
    assert custom["params"] == {
        "sx": {"label": "Rate", "kind": "slider"},
        "ix": {"label": "Glow", "kind": "slider"},
        "c1": {"label": "Custom C", "kind": "slider"},
    }
    assert custom["colors"] == {"col0": {"label": "My Color"}}
    assert "palette" not in custom
    assert [f["code"] for f in custom["flags"]] == ["0", "f"]

    name_to_id = {e["name"]: fx_id for fx_id, e in effects.items()}
    assert name_to_id["Aurora"] == 1

    print("All self-checks passed.")
    print(effects[1])