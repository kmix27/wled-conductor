"""Generate `src/wled_conductor/effect_defs.py` from WLED's effect sources.

Each WLED release defines its effects in `wled00/FX.cpp` as
`"Name@<fxdata>"` strings, the same text `/json/eff` and `/json/fxdata`
serve. This script collects those strings for every stable release from
0.14.0 (the first with effect metadata), keyed by each effect's
`FX_MODE_*` constant, and writes one class per effect with the union of
its controls across releases, described with the text from the WLED
documentation's effects page.

A control whose label changes between releases must be classified
below, as a rename (`RENAMED`: same control, values carry over) or a
redefinition (`REDEFINED`: different behavior, both names kept, each
valid only on its own releases). An unclassified change stops the
script, so a new firmware release can't change what a name means
silently.

Usage:
    ```text
    python scripts/gen_effect_defs.py            # regenerate from the cache
    python scripts/gen_effect_defs.py --refresh  # re-fetch releases first
    python scripts/gen_effect_defs.py --check    # exit 1 if out of date
    ```
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
import textwrap
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from wled_conductor.effects import _class_name, _params_from_metadata  # noqa: E402
from wled_conductor.parse_effect_metadata import _FLAG_DESCRIPTIONS, parse_effect_metadata  # noqa: E402

CACHE = ROOT / "scripts" / "wled_effect_sources.json"
DESCRIPTIONS = ROOT / "scripts" / "wled_effect_descriptions.json"
DOCS_PAGE = "https://kno.wled.ge/features/effects/"
DOCS_SOURCE = "https://raw.githubusercontent.com/wled/WLED-Docs/main/docs/features/effects.md"
OUTPUT = ROOT / "src" / "wled_conductor" / "effect_defs.py"
REPO = "https://github.com/wled/WLED"
FIRST_RELEASE = (0, 14, 0)

# (effect name, old parameter name) -> new name: the same control relabelled.
RENAMED = {
    ("Freqmatrix", "sensivity"): "sensitivity",
    ("Gravfreq", "sensivity"): "sensitivity",
    ("Rolling Balls", "collisions"): "collide",
    ("Drift", "blur_amount"): "blur",
    ("Noisemove", "speed_of_perlin_movement"): "move_speed",
    ("Sine", "intensity"): "scale",
    ("Multi Comet", "intensity"): "fade",
}
# effect name -> (text in the WLED docs' description, replacement): edits
# for text that doesn't read right here, e.g. effect ids, which differ
# between firmware versions.
DESCRIPTION_EDITS = {
    "Chase Rainbow": ("Like 28 but", "Like Chase but"),
}
# (effect name, slot): the slot's control changed behavior between releases.
REDEFINED = {
    ("Scanner", "ix"),
    ("Scanner Dual", "ix"),
    ("Palette", "sx"),
    ("Halloween Eyes", "sx"),
    ("Halloween Eyes", "ix"),
    ("Scrolling Text", "o2"),
}


def _version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in tag.lstrip("v").split("."))


def fetch_releases() -> list[str]:
    """Return every stable release tag from 0.14.0, oldest first."""
    out = subprocess.run(
        ["git", "ls-remote", "--tags", f"{REPO}.git"], check=True, capture_output=True, text=True
    ).stdout
    tags = {line.split("refs/tags/")[1].removesuffix("^{}") for line in out.splitlines()}
    stable = [t for t in tags if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    return sorted((t for t in stable if _version_key(t) >= FIRST_RELEASE), key=_version_key)


def parse_fx_cpp(src: str) -> dict[str, str]:
    """Return `{FX_MODE_constant: "Name@fxdata"}` from an `FX.cpp` source."""
    pattern = r'_data_(FX_MODE_[A-Z0-9_]+)\[\]\s*PROGMEM\s*=\s*((?:"(?:[^"\\]|\\.)*"\s*)+);'
    return {
        m.group(1): "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(2)))
        for m in re.finditer(pattern, src)
    }


def parse_effect_docs(markdown: str) -> dict[str, str]:
    """Return `{effect name: description}` from the WLED docs' effects page.

    Reads the page's effect tables (`| id | name | description | ...`),
    dropping the preview images and markup and ending each description
    with a period. Empty descriptions are left out.
    """
    out = {}
    for line in markdown.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3 or not re.fullmatch(r"\d+", cells[0]):
            continue
        text = re.sub(r"!\[[^\]]*\]\([^)]*\)(\{[^}]*\})?", "", cells[2])
        text = re.sub(r"<br\s*/?>", " ", text)
        text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text).replace("**", "")
        text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", text))).strip()
        if text:
            out[cells[1].replace("**", "")] = text if text.endswith((".", "!", "?")) else text + "."
    return out


def refresh_descriptions() -> None:
    """Fetch the WLED docs' effect descriptions into their cache file."""
    with urllib.request.urlopen(DOCS_SOURCE, timeout=60) as resp:
        descriptions = parse_effect_docs(resp.read().decode())
    if not descriptions:
        raise SystemExit(f"{DOCS_SOURCE}: no effect descriptions found")
    DESCRIPTIONS.write_text(json.dumps(dict(sorted(descriptions.items())), indent=1) + "\n")
    print(f"descriptions: {len(descriptions)} effects", file=sys.stderr)


def refresh_cache() -> None:
    """Fetch every release's effect strings into the cache file."""
    releases = fetch_releases()
    sources: dict[str, dict[str, str]] = {}
    previous = None
    for tag in releases:
        url = f"https://raw.githubusercontent.com/wled/WLED/{tag}/wled00/FX.cpp"
        with urllib.request.urlopen(url, timeout=60) as resp:
            effects = parse_fx_cpp(resp.read().decode())
        if not effects:
            raise SystemExit(f"{tag}: no effect strings found in FX.cpp")
        # Store a release only when it differs from the one before.
        if effects != previous:
            sources[tag] = effects
        previous = effects
        print(f"{tag}: {len(effects)} effects", file=sys.stderr)
    CACHE.write_text(json.dumps({"releases": releases, "sources": sources}, indent=1) + "\n")


def load_releases() -> dict[str, dict[str, str]]:
    """Return `{release: {constant: "Name@fxdata"}}` from the cache."""
    data = json.loads(CACHE.read_text())
    out, current = {}, None
    for tag in data["releases"]:
        current = data["sources"].get(tag, current)
        out[tag.lstrip("v")] = current
    return out


def build(releases: dict[str, dict[str, str]], descriptions: dict[str, str] | None = None) -> list[dict]:
    """Merge every release into one record per effect.

    Args:
        releases: `load_releases()` output.
        descriptions: `{effect name: description}`. Defaults to the
            cached WLED docs descriptions.

    Raises:
        SystemExit: If a control's label changed and isn't classified in
            `RENAMED` or `REDEFINED`.
    """
    if descriptions is None:
        descriptions = json.loads(DESCRIPTIONS.read_text())
    descriptions = dict(descriptions)
    for ename, (old, new) in DESCRIPTION_EDITS.items():
        if old not in descriptions.get(ename, ""):
            raise SystemExit(f"DESCRIPTION_EDITS entry for {ename!r} no longer matches the docs; remove it")
        descriptions[ename] = descriptions[ename].replace(old, new)
    versions = list(releases)
    constants: list[str] = []
    for effects in releases.values():
        constants += [c for c in effects if c not in constants]
    records, problems = [], []
    for const in constants:
        present = [v for v in versions if const in releases[v]]
        newest = present[-1]
        name = releases[newest][const].partition("@")[0]
        params: dict[str, dict] = {}
        slot_names: dict[str, set[str]] = {}
        for v in present:
            vname, _, meta = releases[v][const].partition("@")
            parsed = parse_effect_metadata(vname, 0, meta)
            unknown = sorted({f["code"] for f in parsed["flags"]} - set(_FLAG_DESCRIPTIONS))
            if unknown:
                problems.append(f"{name}: unknown flag codes {unknown} in {v}")
            for pname, p in _params_from_metadata(parsed).items():
                final = RENAMED.get((name, pname), pname)
                rec = params.setdefault(final, {"slot": p.slot, "versions": [], "formerly": set()})
                if rec["slot"] != p.slot:
                    problems.append(f"{name}: {final!r} moves from {rec['slot']} to {p.slot} in {v}")
                rec.update(label=p.label, default=p.default)
                rec["versions"].append(v)
                if final != pname:
                    rec["formerly"].add(pname)
                slot_names.setdefault(p.slot, set()).add(final)
            if v == newest:
                last = parsed
        for slot, names in slot_names.items():
            if len(names) > 1 and (name, slot) not in REDEFINED:
                problems.append(f"{name}: {slot} is {sorted(names)} across releases; classify it")
        for (ename, slot) in REDEFINED:
            if ename == name and len(slot_names.get(slot, ())) < 2:
                problems.append(f"{name}: {slot} is listed in REDEFINED but never changes")
        order = ["sx", "ix", "c1", "c2", "c3", "o1", "o2", "o3"]
        for rec in params.values():
            rec["since"] = rec["versions"][0] if rec["versions"][0] != present[0] else None
            rec["until"] = rec["versions"][-1] if rec["versions"][-1] != present[-1] else None
        records.append(
            {
                "name": name,
                "key": _class_name(name),
                "description": descriptions.get(name),
                "since": present[0],
                "until": newest if newest != versions[-1] else None,
                "declared": last["declared"],
                "uses_palette": "palette" in last or not last["declared"],
                "colors": (
                    {int(k[-1]): v["label"] for k, v in last["colors"].items()}
                    if last["declared"]
                    else {0: "Fx", 1: "Bg", 2: "Cs"}
                ),
                "flags": sorted(f["code"] for f in last["flags"]),
                "defaults": {k: int(v) for k, v in last["defaults"].items() if re.fullmatch(r"-?\d+", v)},
                "params": dict(sorted(params.items(), key=lambda kv: order.index(kv[1]["slot"]))),
            }
        )
    keys = [r["key"] for r in records]
    problems += [f"identifier {k!r} is shared by several effects" for k in keys if keys.count(k) > 1]
    for (ename, old), _ in RENAMED.items():
        if not any(r["name"] == ename and old in p["formerly"] for r in records for p in r["params"].values()):
            problems.append(f"RENAMED entry ({ename!r}, {old!r}) matches nothing")
    if problems:
        raise SystemExit("Unclassified effect changes:\n  " + "\n  ".join(problems))
    return sorted(records, key=lambda r: r["key"].lower())


def _lit(value) -> str:
    """Return a Python literal for `value`, with double-quoted strings."""
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_lit(k)}: {_lit(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        items = ", ".join(_lit(v) for v in value)
        return f"({items},)" if isinstance(value, tuple) and len(value) == 1 else (
            f"({items})" if isinstance(value, tuple) else f"[{items}]"
        )
    return repr(value)


def _range_note(since, until) -> str:
    if since and until:
        return f"WLED {since}-{until}"
    if since:
        return f"WLED {since}+"
    if until:
        return f"up to WLED {until}"
    return ""


def _param_doc(p: dict, name: str) -> str:
    kind = "True/False" if p["slot"] in ("o1", "o2", "o3") else ("0-31" if p["slot"] == "c3" else "0-255")
    text = f"{p['label'].strip()}, {kind} (default {p['default']})."
    notes = [n for n in [_range_note(p["since"], p["until"])] if n]
    if p["formerly"]:
        notes.append("formerly " + ", ".join(f"`{f}`" for f in sorted(p["formerly"])))
    if not notes:
        return text
    note = "; ".join(notes)
    return f"{text} {note[0].upper()}{note[1:]}."


def _flags_doc(flags: list[str]) -> str:
    """Return the docstring line for an effect's fxdata flags.

    Uses the WLED docs' Flags-column symbols. The single-LED flag `0`
    isn't shown, as on that page.
    """
    kinds = {
        "1": "⋮ 1D",
        "2": "▦ 2D",
        "v": "♪ audio-reactive (volume)",
        "f": "♫ audio-reactive (frequency)",
    }
    return "Flags: " + ", ".join(kinds[f] for f in kinds if f in flags) + "."


def render(records: list[dict], versions: list[str]) -> str:
    """Return the source of `effect_defs.py`."""
    first, last = versions[0], versions[-1]
    out = [
        f'''"""Every effect WLED {first} to {last} defines, as a class.

Generated by `scripts/gen_effect_defs.py` from each release's
`wled00/FX.cpp`; regenerate it rather than editing it. Each class has
the union of the effect's controls across those releases; a control
that exists only on some releases says which in its description, and
a controller resolves names against its own effect list when a value
is queued.

Use the classes through `Installation.fx` or `Device.fx`, which only
offer the effects a controller reports.

Effect descriptions are from the WLED documentation's effects page
({DOCS_PAGE}, MIT license). Each class's
Flags line uses that page's symbols, read from the newest release's
fxdata: ⋮ 1D, ▦ 2D, ♪ audio-reactive (volume), ♫ audio-reactive
(frequency).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Mapping, Optional

from wled_conductor.effects import Effect, EffectCatalog, EffectParam, _params

FIRMWARE_RANGE = ("{first}", "{last}")
"""The oldest and newest releases these classes were generated from."""''']
    for r in records:
        note = _range_note(r["since"] if r["since"] != first else None, r["until"])
        doc = [f"{r['name']}{f' ({note})' if note else ''}."]
        if r["description"]:
            doc += [""] + textwrap.wrap(r["description"], 75)
        if not r["declared"]:
            doc += ["", "Declares no controls; WLED's UI shows speed and intensity."]
        doc += ["", _flags_doc(r["flags"])]
        if r["params"]:
            doc += ["", "Args:"]
            for n, p in r["params"].items():
                # Docstring lines stay within 79 columns, counting the class indent.
                doc += textwrap.wrap(
                    f"{n}: {_param_doc(p, n)}", 75, initial_indent="    ", subsequent_indent="        "
                )
        doc_text = "\n".join(("    " + d if d else "") for d in doc).lstrip()
        lines = [
            "",
            "",
            "@dataclass(frozen=True, kw_only=True, eq=False, repr=False)",
            f"class {r['key']}(Effect):",
            f'    """{doc_text}\n    """',
            "",
            f"    wled_name: ClassVar[str] = {_lit(r['name'])}",
            f"    key: ClassVar[str] = {_lit(r['key'])}",
            f"    since: ClassVar[str] = {_lit(r['since'])}",
            f"    until: ClassVar[Optional[str]] = {_lit(r['until'])}",
            f"    declared: ClassVar[bool] = {r['declared']!r}",
            f"    uses_palette: ClassVar[bool] = {r['uses_palette']!r}",
            f"    colors: ClassVar[Mapping[int, str]] = {_lit(r['colors'])}",
            f"    flags: ClassVar[frozenset[str]] = frozenset({_lit(r['flags']) if r['flags'] else ''})",
            f"    wled_defaults: ClassVar[Mapping[str, int]] = {_lit(r['defaults'])}",
            "    params: ClassVar[Mapping[str, EffectParam]] = _params(",
        ]
        for n, p in r["params"].items():
            extra = ""
            if p["since"]:
                extra += f", since={_lit(p['since'])}"
            if p["until"]:
                extra += f", until={_lit(p['until'])}"
            if p["formerly"]:
                extra += f", formerly={_lit(tuple(sorted(p['formerly'])))}"
            args = f"{_lit(n)}, {_lit(p['slot'])}, {_lit(p['label'])}, {p['default']!r}{extra}"
            lines.append(f"        EffectParam({args}),")
        lines.append("    )")
        for n, p in r["params"].items():
            typ = "bool" if p["slot"] in ("o1", "o2", "o3") else "int"
            lines.append(f"    {n}: Optional[{typ}] = None")
            field_doc = f'    """{_param_doc(p, n)}"""'
            if len(field_doc) > 79:
                wrapped = textwrap.wrap(_param_doc(p, n), 72)
                field_doc = '    """' + "\n    ".join(wrapped) + '\n    """'
            lines.append(field_doc)
        out.append("\n".join(lines))
    out.append(
        "\n\nEFFECTS: tuple[type[Effect], ...] = (\n"
        + "".join(f"    {r['key']},\n" for r in records)
        + ")\n"
        + '"""Every generated class."""\n'
    )
    out.append(
        '\n\nclass Effects(EffectCatalog):\n'
        '    """The effect catalog type, with every generated class declared.\n\n'
        "    `Installation.fx` and `Device.fx` are `Effects`, so editors know\n"
        "    each class's signature. At runtime only the effects a controller\n"
        "    reports are present; the rest raise `AttributeError`.\n"
        '    """\n\n'
        + "".join(f"    {r['key']}: type[{r['key']}]\n" for r in records)
    )
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--refresh", action="store_true", help="re-fetch every release first")
    parser.add_argument("--check", action="store_true", help="exit 1 if effect_defs.py is out of date")
    args = parser.parse_args()
    if args.refresh:
        refresh_cache()
        refresh_descriptions()
    releases = load_releases()
    source = render(build(releases), list(releases))
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text() != source:
            raise SystemExit(f"{OUTPUT.relative_to(ROOT)} is out of date; run scripts/gen_effect_defs.py")
        return
    OUTPUT.write_text(source)
    print(f"wrote {OUTPUT.relative_to(ROOT)}: {source.count('@dataclass')} effects", file=sys.stderr)


if __name__ == "__main__":
    main()
