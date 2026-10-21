"""Parse WLED's `/json/fxdata` effect metadata into structured dicts.

Each fxdata entry is a compact, semicolon-delimited string,
`<params>;<colors>;<palette>;<flags>;<defaults>`; Aurora's, for example,
is `"!,!;;!;1;sx=24,pal=50"`. See the "Effect metadata" section of
https://kno.wled.ge/interfaces/json-api/.

Controls an effect doesn't use are left out rather than flagged: `"c2"`
missing from `params` means the effect ignores it. The exception is an
undeclared effect (empty fxdata, e.g. Solid), where `"declared"` is
`False` and missing params mean "no metadata", not "uses nothing".

Example:
    ```python
    effects = parse_effects(names, fx_data)  # names from /json "effects"
    effects[9]["name"]          # "Aurora"
    effects[9]["params"]["sx"]  # {"label": "Effect speed", "kind": "slider"}
    effects[9]["defaults"]      # {"sx": "24", "pal": "50"}
    flow = effects[4]
    assert [f["code"] for f in flow["flags"]] == ["1"]
    assert flow["defaults"] == {"pal": "11"}

    name_to_id = {e["name"]: fx_id for fx_id, e in effects.items()}
    ```
"""

from __future__ import annotations

# Section 1 ("<params>"): up to 5 sliders, then up to 3 checkboxes, in this
# fixed order -- these are exactly Segment's fx/sx/ix/c1/c2/c3/o1/o2/o3
# fields in wled_conductor's models.py.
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
    """Parse a comma-separated positional label section (params or colors).

    A missing or empty label means the slot is disabled and is left out;
    `"!"` means the default label; anything else is a custom label.

    Args:
        section: The raw section text.
        field_names: The field for each position.
        default_labels: The default label for each position.

    Returns:
        `{field: label}` for enabled slots.
    """
    raw = section.split(",") if section else []
    slots = {}
    for i, field in enumerate(field_names):
        label = raw[i] if i < len(raw) else ""
        if label == "":
            continue  # disabled -- leave it out
        slots[field] = default_labels[i] if label == "!" else label
    return slots


def parse_effect_metadata(name: str, fx_id: int, meta: str) -> dict:
    """Parse one effect's fxdata string into a description of its controls.

    Unused sliders, checkboxes, colors and palette are left out: a field
    missing from `params`/`colors`, or a missing `"palette"` key, means
    the effect doesn't use it. That only holds for a declared effect: an
    empty string (e.g. Solid, Oscillate on 16.0.1) is undeclared, and
    WLED's UI then shows speed, intensity, all three colors and the
    palette. A numeric palette section (e.g. 0.14.4's Police, `"0"`)
    hides the palette control, so it counts as no palette.

    Flags and defaults are read the way WLED reads them: an empty flags
    section (or an undeclared effect) is flag `"1"`, and defaults come
    from the last section when it holds `key=value` pairs, even if
    sections before it are missing.

    Args:
        name: The effect name.
        fx_id: The effect id.
        meta: The raw fxdata string.

    Returns:
        `{"id", "name", "params", "colors", "flags", "defaults", "raw",
        "declared"}`, plus `"palette"` if the effect uses one. `params`
        maps `sx`...`o3` to `{"label", "kind"}` (`"slider"` or
        `"checkbox"`); `colors` maps `col0`...`col2` to `{"label"}`.
    """
    sections = meta.split(";")
    # WLED's firmware reads defaults from after the last ";", wherever it
    # falls, so a string that skips the flags section (Flow Stripe's
    # "...;;!;pal=11") still has defaults rather than flags "pal=11".
    defaults_section = ""
    if len(sections) > 1 and "=" in sections[-1]:
        defaults_section = sections.pop()
    sections += [""] * (4 - len(sections))  # tolerate trailing sections WLED omits
    params_section, colors_section, palette_section, flags_section = sections[:4]
    # WLED's UI reads no flags as "1".
    flags_section = flags_section or "1"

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
    """Return whether a string parses as a number."""
    try:
        float(s)
    except ValueError:
        return False
    return True


def parse_effects(names: list[str], fx_data: list[str]) -> dict:
    """Parse every effect's metadata, keyed by effect id.

    Keyed by id because that's what a segment's `fx` takes.

    Args:
        names: Effect names from `/json`'s `effects` array.
        fx_data: Metadata strings from `GET /json/fxdata`, index-aligned
            with `names`.

    Returns:
        `{fx_id: parse_effect_metadata(...)}`.

    Raises:
        ValueError: If the lists differ in length, which would mis-map
            names to ids.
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
    names = ["Solid", "Aurora", "Fireworks 1D", "Custom Thing", "Flow Stripe"]
    fx_data = [
        "",  # Solid: undeclared, so flag "1" and nothing else
        "!,!;;!;1;sx=24,pal=50",  # documented example
        "!,!,,,,!,,;!,!,Cs;!;1v",  # speed+intensity sliders, 1 checkbox, 2 colors, palette on, 1D+volume-reactive
        "Rate,Glow,Custom C;My Color;;0f",  # custom labels, single-LED + frequency-reactive, no palette
        "Hue speed,Effect speed;;!;pal=11",  # flags section skipped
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
    assert [f["code"] for f in effects[0]["flags"]] == ["1"]  # no flags -> "1"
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

    flow = effects[4]
    assert [f["code"] for f in flow["flags"]] == ["1"]
    assert flow["defaults"] == {"pal": "11"}

    name_to_id = {e["name"]: fx_id for fx_id, e in effects.items()}
    assert name_to_id["Aurora"] == 1

    print("All self-checks passed.")
    print(effects[1])