"""Run the documentation's example code against fake controllers.

Every example page includes code from `docs/examples/*.py` (via snippet
sections), and this module runs those functions in order on a fake
installation -- so the code on the site is code that works.

Printed output is checked too: in an example, comment lines directly
after a `print(...)` line (or a trailing comment on it, up to ` -- `), or
starting with `# prints:` (a message the package logs, which the
tutorial's `show_log()` prints), are the expected output, compared with
what the call actually printed, ignoring whitespace and the "ran
command" line `show_log()` shows for every push; `...` in the expected
output matches anything.
Functions with no `print()` aren't checked. Interactive-only functions (a prompt, a notebook
widget) are compiled but not run.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib.util
import inspect
import io
import re
from pathlib import Path

import pytest

from conftest import make_json_blob
from wled_conductor.palette_defs import BUILTIN_PALETTES

EXAMPLES = Path(__file__).resolve().parent.parent / "docs" / "examples"

# The demo installation every example uses: a pergola on two controllers,
# each driving four 100-pixel strings (a 40-pixel post, then a 60-pixel
# beam).
DEMO_IPS = {"p0": "192.0.2.10", "p1": "192.0.2.11"}
STRING_PINS = [16, 17, 18, 19]
STRING_LEN = 100
# The first dozen effects, then Glitter, at their real WLED ids.
EFFECTS = [
    "Solid", "Blink", "Breathe", "Wipe", "Wipe Random", "Random Colors",
    "Sweep", "Dynamic", "Colorloop", "Rainbow", "Scan", "Scan Dual",
] + [f"Effect {i}" for i in range(12, 87)] + ["Glitter"]
# Their real 16.0.1 fxdata; the placeholders are undeclared.
FXDATA = [
    "", "!,Duty cycle;!,!;!;01", "!;!,!;!;01", "!,!;!,!;!", "!;;!", "!,Fade time;;!;01",
    "!,!;!,!;!", "!,!,,,,Smooth;;!", "!,Saturation;;!;01", "!,Size;;!",
    "!,# of dots,,,,,Overlay;!,!,!;!", "!,# of dots,,,,,Overlay;!,!,!;!",
] + [""] * 75 + ["!,!,,,,,Overlay;,,Glitter color;!;;pal=11,m12=0"]
# Every 16.0.1 palette, at its real WLED id.
PALETTES = [p.name for p in BUILTIN_PALETTES]
# Lava's real gradient, as /json/palx reports its 16 colors.
LAVA = [
    [i * 17, *bytes.fromhex(c)]
    for i, c in enumerate(
        "000000 800000 000000 800000 8b0000 8b0000 800000 8b0000 "
        "8b0000 8b0000 ff0000 ffa500 ffffff ffa500 ff0000 8b0000".split()
    )
]


def _demo_blob(ip: str) -> dict:
    buses = [
        {"pin": [pin], "start": i * STRING_LEN, "len": STRING_LEN, "order": 0, "type": 22}
        for i, pin in enumerate(STRING_PINS)
    ]
    blob = make_json_blob(ip, n_seg=1, seg_len=STRING_LEN * len(STRING_PINS), buses=buses)
    blob["info"].update({"ver": "16.0.1", "arch": "esp32", "cpalcount": 0, "umpalcount": 0})
    blob["effects"] = EFFECTS
    blob["palettes"] = PALETTES
    blob["fxdata"] = FXDATA
    blob["_palx_entries"] = {8: LAVA}
    return blob


@pytest.fixture
def demo(fake_wled, monkeypatch, tmp_path):
    """Fake pergola controllers, and every local store under `tmp_path`."""
    for ip in DEMO_IPS.values():
        fake_wled._blobs[ip] = _demo_blob(ip)
    data = tmp_path / ".wled_conductor"
    for target, path in [
        ("wled_conductor.boundary_finder.DEFAULT_STORE_PATH", data / "boundary_indices.json"),
        ("wled_conductor.preset_sync.DEFAULT_STORE_PATH", data / "synced_presets.json"),
        ("wled_conductor.palette_sync.DEFAULT_STORE_PATH", data / "synced_palettes.json"),
    ]:
        monkeypatch.setattr(target, path)

    real_sleep = asyncio.sleep

    # No waiting, but still a turn of the event loop, so background
    # tasks (a stream's feeds) run. This replaces asyncio.sleep everywhere.
    async def no_sleep(*_args, **_kwargs):
        await real_sleep(0)

    monkeypatch.setattr("wled_conductor.installation.asyncio.sleep", no_sleep)
    return fake_wled


def _load(name: str):
    path = EXAMPLES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"docs_examples_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _expected_output(func) -> str:
    """Return the expected-output comments of an example function."""
    path = Path(func.__code__.co_filename)
    lines = path.read_text().splitlines()
    tree = ast.parse(path.read_text())
    tops = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    i = next(i for i, n in enumerate(tops) if n.name == func.__name__)
    # Up to the next function, not end_lineno: trailing comments count.
    end = tops[i + 1].lineno - 1 if i + 1 < len(tops) else len(lines)
    body = lines[tops[i].lineno : end]
    expected = []
    after_print = False
    for line in body:
        stripped = line.strip()
        if stripped.startswith("print("):
            after_print = True
            if "#" in stripped:
                expected.append(stripped.split("#", 1)[1].split(" -- ", 1)[0])
            continue
        if stripped.startswith("# prints:"):
            # Output printed by the package itself, not by a print() call.
            expected.append(stripped[len("# prints:"):])
            after_print = True
            continue
        if after_print and stripped.startswith("#") and not stripped.startswith("# --8<--"):
            expected.append(stripped[1:])
            continue
        after_print = False
    return "".join(expected)


async def _run(func, *args):
    """Run one example step; check its printed output; return its result."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = await func(*args)
    source = inspect.getsource(func)
    if "print(" not in source and "# prints:" not in source:
        return result  # only the example's own prints are checked
    # With show_log(), every push's command is printed; examples don't show it.
    printed = "".join(
        line for line in out.getvalue().splitlines(keepends=True) if " ran command: " not in line
    )
    want = re.sub(r"\s+", "", _expected_output(func))
    got = re.sub(r"\s+", "", printed)
    # "..." in expected output matches anything (timestamps, ids).
    pattern = ".*?".join(re.escape(part) for part in want.split("..."))
    assert re.fullmatch(pattern, got), f"{func.__name__} printed:\n{printed}"
    return result


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.py")), ids=lambda p: p.name)
def test_example_compiles(path):
    compile(path.read_text(), str(path), "exec")


async def _tutorial_installation():
    """Run the whole tutorial; return its installation, ready for more."""
    t = _load("tutorial")
    inst = await t.connect()
    for step in (t.mark, t.generate, t.apply, t.tag, t.first_look, t.keep):
        await step(inst)
    return inst


async def test_concepts(demo):
    c = _load("concepts")
    inst = await _tutorial_installation()
    await _run(c.namespace, inst)
    await _run(c.tags, inst)


async def test_tutorial(demo):
    t = _load("tutorial")
    inst = await _run(t.connect)
    await _run(t.look_at_buses, inst)
    await _run(t.sweep, inst)
    await _run(t.mark, inst)
    await _run(t.generate, inst)
    await _run(t.apply, inst)
    await _run(t.tag, inst)
    await _run(t.first_look, inst)
    await _run(t.keep, inst)
    await _run(t.reconnect)


async def test_operations(demo):
    ops = _load("operations")
    inst = await _tutorial_installation()
    # Someone edits p1's segment 5 in the WLED app.
    seg = demo._blobs[DEMO_IPS["p1"]]["state"]["seg"][5]
    seg.update(grp=3, fx=7)
    await _run(ops.drift, inst)
    await _run(ops.changes, inst)
    await _run(ops.reapply, inst)
    await _run(ops.undo, inst)
    await _run(ops.recover, inst)
    # Someone hand-edits the config file after it was loaded.
    path = inst.cfg.path
    path.write_text(path.read_text().replace('"schema": 1', '"schema": 1, "note": "edited"'))
    await _run(ops.hand_edit, inst)


async def test_guides(demo):
    g = _load("guides")
    inst = await _tutorial_installation()
    await _run(g.home)
    for step in (
        g.by_name, g.by_tag, g.tagging, g.per_controller,
        g.colors, g.find_colors, g.effects, g.palettes, g.motion, g.brightness, g.try_it,
        g.switch, g.overlays, g.plan, g.mixed,
    ):
        await _run(step, inst)


async def test_presets_and_palettes(demo):
    sh = _load("sharing")
    inst = await _tutorial_installation()
    await _run(sh.save, inst)
    await _run(sh.recall, inst)
    await _run(sh.playlist, inst)
    await _run(sh.push, inst)
    # Someone makes a second custom palette on p0 in WLED's editor.
    p0_blob = demo._blobs[DEMO_IPS["p0"]]
    p0_blob["_palx_entries"][199] = [[0, 255, 0, 0], [255, 0, 0, 255]]
    p0_blob["info"]["cpalcount"] = 2
    await _run(sh.propagate, inst)
    # A third controller joins.
    demo._blobs["192.0.2.12"] = _demo_blob("192.0.2.12")
    inst = await _run(sh.backfill, inst)
    await _run(sh.check_palettes, inst)
    await _run(sh.fix_palettes, inst)


async def test_single_controller(demo):
    s1 = _load("single")
    demo._blobs["192.0.2.20"] = _demo_blob("192.0.2.20")
    await _run(s1.as_installation)
    await _run(s1.as_device)


async def test_live_view(demo):
    import matplotlib.pyplot as plt

    lv = _load("live_view")
    inst = await _tutorial_installation()
    for step in (lv.runs, lv.columns, lv.capture, lv.stream, lv.record, lv.record_open, lv.svg, lv.draw):
        await _run(step, inst)
    plt.close("all")
